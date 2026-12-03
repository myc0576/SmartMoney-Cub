import base64
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from smartmoney_cub_harness import mycevo_bridge
from smartmoney_cub_harness.evidence_pack import PACK_MANIFEST_NAME, PACK_SEAL_NAME, build_evidence_pack
from smartmoney_cub_harness.evidence_pack_v2 import PACK_SCHEMA_V2
from smartmoney_cub_harness.evidence_signing import SIGNATURE_NAME, PackSigner, canonical_bytes, generate_keypair
from smartmoney_cub_harness.mycevo_bridge import DestinationNotAuthorizedError, export_redacted_mycevo_candidate
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from test_scientific_v2 import outcome, toy


PRIVATE_FIELDS = {
    "raw_trades": [{"trade_id": "private-trade", "order_id": "private-order", "symbol": "600519.SH"}],
    "holdout_details": {"holdout_samples": [{"episode_id": "private-episode", "account_id": "private-account"}]},
    "window_start": "2026-05-01",
    "window_end": "2026-06-01",
    "private_thresholds": {"raw_dsl_thresholds": {"sensitivity": 0.87654321}},
}
PARENT_HASH = "a" * 64


@pytest.fixture
def make_pack(tmp_path):
    def build(*, signed=True, metrics=None, shadow=None, sample_count=10, gate_version="promotion_gate.v1"):
        decision, manifest, market = toy()
        run = tmp_path / "run"
        run.mkdir()
        for filename, payload in {
            "decision.json": decision,
            "run_manifest.json": manifest,
            "market_slice.json": market,
            "outcome_v2.json": outcome(decision, market),
        }.items():
            (run / filename).write_bytes(canonical_bytes(payload))
        private = tmp_path / "toy.key"
        public = tmp_path / "toy.pub"
        if signed:
            generate_keypair(private, public)
        pack = tmp_path / "pack"
        rule = {"rule_id": "private-rule", "parent_hash": PARENT_HASH, **PRIVATE_FIELDS}
        signer_name = "toy signer named 600519.SH"
        sealed = build_evidence_pack(
            pack, [run] * sample_count, rule, horizon="d3", pack_version="v2",
            signing_key=private if signed else None, signer=signer_name,
        )
        sealed.update(PRIVATE_FIELDS, gate_version=gate_version)
        if metrics is not None:
            sealed["aggregate_metrics"] = metrics
        if shadow is not None:
            sealed["shadow_summary"] = shadow
        content = canonical_bytes(sealed)
        digest = hashlib.sha256(content).hexdigest()
        (pack / PACK_MANIFEST_NAME).write_bytes(content)
        (pack / PACK_SEAL_NAME).write_text(digest + "\n", encoding="ascii")
        if signed:
            (pack / SIGNATURE_NAME).write_bytes(PackSigner.load(private, signer_name).sign(content, digest))
        return pack, public, sealed, digest

    return build


def _files(directory):
    return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _workspace(directory: Path) -> Path:
    (directory / ".mycevo").mkdir(parents=True)
    (directory / ".mycevo/config.yaml").write_text("version: 1\nproduct: MycEvo\n", encoding="utf-8")
    (directory / "registry").mkdir()
    (directory / "registry/knowledge.yaml").write_text("version: 1\nknowledge: []\n", encoding="utf-8")
    return directory


def test_redacted_export_allowlist_snapshot(make_pack, tmp_path):
    pack, public, sealed, digest = make_pack(
        metrics={
            "sample_count": 10, "false_alert_rate": 0.3,
            "nested": [{"bucket": {"count": 3, "rate": 0.333333, "symbol": "600519.SH"}}],
        },
        shadow={
            "aligned_event_count": 26, "trading_days_observed": 12, "drift_status": "stable",
            "hard_violation_count": 0, "unknown": PRIVATE_FIELDS, "window_start": "2026-05-01",
        },
    )
    destination = tmp_path / "authorized" / "export"
    source_before = _files(pack)
    result = export_redacted_mycevo_candidate(
        pack, output_dir=destination, allowed_destination_roots=[destination.parent], trusted_keys=[public],
    )
    expected = {
        "schema_version": "smartmoney_cub_mycevo_candidate.v2",
        "status": "pending validation",
        "safety": SAFETY_DECLARATION,
        "candidate_hash": sealed["hashes"]["rule_candidate.json"],
        "parent_hash": PARENT_HASH,
        "pack_schema": PACK_SCHEMA_V2,
        "pack_digest": digest,
        "signature_status": "verified",
        "signer_key_id": sealed["signing"]["key_id"],
        "gate_version": "promotion_gate.v1",
        "promotion_eligible": False,
        "shadow_summary": {
            "aligned_event_count": 26, "trading_days_observed": 12, "drift_status": "stable", "hard_violation_count": 0,
        },
        "aggregate_metrics": {"suppressed_small_cell": True},
        "redaction_policy_version": "v1",
        "promotion_performed": False,
    }
    assert _files(destination) == {Path("candidate.json"): canonical_bytes(expected)}
    assert result == {
        **expected, "candidate": "candidate.json",
        "candidate_id": "smcub-v2-" + hashlib.sha256(canonical_bytes(expected)).hexdigest(),
    }
    assert _files(pack) == source_before


def test_allowlisted_values_and_threshold(make_pack, tmp_path):
    pack, public, _, _ = make_pack(
        gate_version="600519.SH",
        shadow={
            "aligned_event_count": 12, "trading_days_observed": 11, "drift_status": "private-account",
            "hard_violation_count": 0,
        },
        metrics={
            "sample_count": 10, "false_alert_rate": 0.2,
            "coverage": {"sample_count": 10, "raw_trades": [{"symbol": "600519.SH"}]},
            "log_loss": float("nan"),
            "baseline_log_loss": float("inf"),
        },
    )
    options = {"allowed_destination_roots": [tmp_path], "trusted_keys": [public]}
    result = export_redacted_mycevo_candidate(pack, output_dir=tmp_path / "export", **options)
    assert result["gate_version"] is None
    assert result["shadow_summary"] == {
        "aligned_event_count": 12, "trading_days_observed": 11, "hard_violation_count": 0,
    }
    assert result["aggregate_metrics"] == {"sample_count": 10, "false_alert_rate": 0.2}
    strict = export_redacted_mycevo_candidate(
        pack, output_dir=tmp_path / "strict", min_cell_count=13, **options,
    )
    assert strict["aggregate_metrics"] == strict["shadow_summary"] == {"suppressed_small_cell": True}


@pytest.mark.parametrize("metrics", [
    {"total_sample_count": 15, "effective_sample_count": 12, "coverage": 0.8},
    {"sample_count": 15, "coverage": 0.8, "breakdown": [{"resolved_sample_count": 3}]},
    {"coverage": 0.8},
])
def test_aggregate_without_safe_denominator_is_suppressed(make_pack, tmp_path, metrics):
    pack, public, _, _ = make_pack(metrics=metrics)
    result = export_redacted_mycevo_candidate(
        pack, output_dir=tmp_path / "export", allowed_destination_roots=[tmp_path], trusted_keys=[public],
    )
    assert result["aggregate_metrics"] == {"suppressed_small_cell": True}


@pytest.mark.parametrize(("cell", "reason"), [
    ({"trade_id": "private-trade"}, "forbidden field"),
    ({"count": 3}, "small cell"),
])
def test_recursive_self_audit_fails_closed(make_pack, tmp_path, monkeypatch, cell, reason):
    pack, public, _, _ = make_pack(sample_count=1)
    destination = tmp_path / "export"
    monkeypatch.setattr(mycevo_bridge, "_redact_metrics", lambda *_: {"nested": [{"cell": cell}]})
    with pytest.raises(ValueError, match=reason):
        export_redacted_mycevo_candidate(
            pack, output_dir=destination, allowed_destination_roots=[tmp_path], trusted_keys=[public],
        )
    assert not destination.exists()


@pytest.mark.parametrize(("case", "signature_status", "reason"), [
    ("unsigned", "unsigned", "signature_required"),
    ("untrusted", "untrusted_key", "untrusted_key"),
    ("bad_signature", "invalid_signature", "invalid_signature"),
    ("changed_sample", "verified", "evidence_replay_failed"),
])
def test_failed_verification_leaves_destinations_pristine(make_pack, tmp_path, case, signature_status, reason):
    pack, public, _, _ = make_pack(signed=case != "unsigned", sample_count=1)
    if case == "bad_signature":
        signature = pack / SIGNATURE_NAME
        payload = json.loads(signature.read_bytes())
        content = bytearray(base64.b64decode(payload["signature"]))
        content[0] ^= 1
        payload["signature"] = base64.b64encode(content).decode("ascii")
        signature.write_bytes(canonical_bytes(payload))
    elif case == "changed_sample":
        path = pack / "samples/toy/decision.json"
        path.write_bytes(path.read_bytes() + b" ")
    trusted_keys = [] if case in {"unsigned", "untrusted"} else [public]
    workspace = _workspace(tmp_path / "workspace")
    before = _files(workspace)
    source_before = _files(pack)
    destination = tmp_path / "unused" / "export"
    options = {
        "allowed_destination_roots": [tmp_path], "trusted_keys": trusted_keys, "require_signature": True,
    }
    for arguments in ({"output_dir": destination}, {"mycevo_workspace": workspace}):
        assert export_redacted_mycevo_candidate(pack, **arguments, **options) == {
            "status": "blocked", "signature_status": signature_status, "reason": reason,
            "promotion_performed": False, "safety": SAFETY_DECLARATION,
        }
    assert not destination.parent.exists()
    assert _files(workspace) == before
    assert _files(pack) == source_before


def test_unsigned_requires_explicit_opt_out_and_suppresses_small_replay(make_pack, tmp_path):
    pack, _, _, _ = make_pack(signed=False, sample_count=3, metrics={"count": 40, "false_alert_rate": 0.2})
    destination = tmp_path / "export"
    options = {"output_dir": destination, "allowed_destination_roots": [tmp_path]}
    assert export_redacted_mycevo_candidate(pack, **options)["reason"] == "signature_required"
    assert not destination.exists()
    result = export_redacted_mycevo_candidate(pack, require_signature=False, **options)
    assert result["signature_status"] == "unsigned"
    assert result["signer_key_id"] is None
    assert result["aggregate_metrics"] == {"suppressed_small_cell": True}


def test_destination_resolution_rejects_escape_before_reading_pack(tmp_path):
    authorized = tmp_path / "allowed"
    authorized.mkdir()
    outside = tmp_path / "allowed-sibling"
    outside.mkdir()
    escape = authorized / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    for destination in (outside / "export", authorized / ".." / outside.name / "export", escape / "export"):
        for argument in ("output_dir", "mycevo_workspace"):
            with pytest.raises(DestinationNotAuthorizedError):
                export_redacted_mycevo_candidate(
                    tmp_path / "absent-pack", allowed_destination_roots=[authorized], **{argument: destination},
                )
    with pytest.raises(DestinationNotAuthorizedError):
        export_redacted_mycevo_candidate(
            tmp_path / "absent-pack", output_dir=authorized / "export", allowed_destination_roots=[],
        )
    assert list(authorized.iterdir()) == [escape]
    assert list(outside.iterdir()) == []


def test_workspace_rejects_internal_symlink(make_pack, tmp_path):
    pack, public, _, _ = make_pack(sample_count=1)
    workspace = _workspace(tmp_path / "workspace")
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / ".mycevo/runs").symlink_to(outside, target_is_directory=True)
    before = _files(workspace)
    with pytest.raises(DestinationNotAuthorizedError):
        export_redacted_mycevo_candidate(
            pack, mycevo_workspace=workspace, allowed_destination_roots=[workspace], trusted_keys=[public],
        )
    assert list(outside.iterdir()) == []
    assert _files(workspace) == before


@pytest.mark.parametrize("workspace_mode", [False, True])
def test_repeated_exports_reuse_registration_and_bytes(make_pack, tmp_path, workspace_mode):
    pack, public, _, _ = make_pack()
    destination = tmp_path / "destination"
    if workspace_mode:
        arguments = {"mycevo_workspace": _workspace(destination)}
    else:
        arguments = {"output_dir": destination}

    def export(_):
        return export_redacted_mycevo_candidate(
            pack, allowed_destination_roots=[tmp_path], trusted_keys_dir=public.parent, **arguments,
        )

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(export, range(4)))
    result = results[0]
    assert results == [result] * len(results)
    assert result["aggregate_metrics"] == {
        "total_sample_count": 10, "effective_sample_count": 10, "coverage": 1.0,
        "brier_score": 0.09, "log_loss": 0.3567, "baseline_brier_score": 0.25, "baseline_log_loss": 0.6931,
    }
    before = {path: hashlib.sha256(content).hexdigest() for path, content in _files(destination).items()}
    artifact = destination / result["candidate"]
    assert artifact.is_file()
    modified = artifact.stat().st_mtime_ns
    assert export(0) == result
    assert {path: hashlib.sha256(content).hexdigest() for path, content in _files(destination).items()} == before
    assert artifact.stat().st_mtime_ns == modified
    if workspace_mode:
        items = yaml.safe_load((destination / "registry/knowledge.yaml").read_bytes())["knowledge"]
        assert len(items) == 1
        assert items[0]["id"] == result["candidate_id"]
        assert items[0]["path"] == result["candidate"]
        assert items[0]["promotion_performed"] is False
        assert list((destination / ".mycevo/runs").iterdir()) == [artifact.parent]


@pytest.mark.skipif(not os.environ.get("MYCEVO_LAB01_CLI"), reason="set MYCEVO_LAB01_CLI to a local MycEvo checkout CLI")
def test_real_mycevo_validates_and_recalls_redacted_candidate(make_pack, tmp_path):
    pack, public, _, _ = make_pack(sample_count=1)
    workspace = tmp_path / "workspace"
    cli = [os.environ["MYCEVO_LAB01_CLI"], "--root", str(workspace)]
    env = dict(os.environ, MYCEVO_USER_ROOT=str(tmp_path / "user"), MYCEVO_DATA_ROOT=str(tmp_path))
    env.pop("PYTHONPATH", None)

    def mycevo(*args):
        child = subprocess.run(cli + list(args), env=env, text=True, capture_output=True, timeout=60)
        assert child.returncode == 0, child.stdout + child.stderr
        return json.loads(child.stdout)

    assert mycevo("init", "--json")["ok"]
    exported = export_redacted_mycevo_candidate(
        pack, mycevo_workspace=workspace, allowed_destination_roots=[tmp_path], trusted_keys=[public],
    )
    validation = mycevo("registry", "validate")
    assert validation["ok"] and validation["warnings"] == []
    found = mycevo("recall", "--query", "redacted review candidate", "--json")
    candidate = next(item for item in found["results"] if item["id"] == exported["candidate_id"])
    assert candidate["status"] == "pending validation"
    assert candidate["path"] == exported["candidate"]
