"""Export verified Smartmoney-Cub evidence as a pending MycEvo candidate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from errno import EEXIST, ENOTEMPTY
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from smartmoney_cub_harness.evidence_pack import _load_pack, read_verified_candidate, replay_evidence_pack
from smartmoney_cub_harness.evidence_pack_v2 import PACK_SCHEMA_V2, REPLAY_SCHEMA_V2, recompute_pack
from smartmoney_cub_harness.evidence_signing import SIGNATURE_NAME, canonical_bytes, verify_signature
from smartmoney_cub_harness.local_files import atomic_write_bytes, scoped_artifact
from smartmoney_cub_harness.outcome_v2 import finite_number
from smartmoney_cub_harness.safety import SHA256_RE
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION


class DestinationNotAuthorizedError(ValueError):
    """The selected path falls outside the authorized export boundary."""


_REDACTION_FORBIDDEN_KEYS = frozenset({
    "samples", "raw_trades", "holdout_details", "holdout_samples",
    "trade_id", "order_id", "account_id", "round_trip_id", "episode_id",
    "symbol", "instrument_id", "window_start", "window_end", "decision_time",
    "entry_time", "exit_time", "private_thresholds", "raw_dsl_thresholds",
})
_AGGREGATE_COUNTS = ("count", "sample_count", "total_sample_count", "effective_sample_count")
_METRIC_DENOMINATORS = frozenset((*_AGGREGATE_COUNTS, "denominator", "n"))
_CELL_COUNTS = _METRIC_DENOMINATORS | {"bin_count", "bucket_count", "cell_count", "aligned_event_count", "trading_days_observed"}
_AGGREGATE_RATES = (
    "coverage", "false_alert_rate", "missed_opportunity_rate", "risk_contract_violation_rate",
    "brier_score", "baseline_brier_score",
)
_AGGREGATE_LOSSES = ("log_loss", "baseline_log_loss")
_DRIFT_STATES = frozenset({
    "stable", "no_drift", "drift_detected", "drift", "pending", "unavailable", "insufficient_data",
})
_GATE_VERSION = re.compile(r"(?:(?:promotion[._-])?gate[._-])?v[1-9][0-9]{0,2}")


def export_redacted_mycevo_candidate(
    pack_dir: str | Path,
    *,
    allowed_destination_roots: Sequence[Path],
    output_dir: str | Path | None = None,
    mycevo_workspace: str | Path | None = None,
    trusted_keys: Sequence[str | Path] | None = None,
    trusted_keys_dir: str | Path | None = None,
    require_signature: bool = True,
    min_cell_count: int = 10,
) -> dict[str, Any]:
    """Verify a v2 pack without modifying it and publish one redacted candidate.

    Return a blocked status on verification failure. On success, the candidate
    path is relative to the output directory or workspace. Workspace registration
    uses the existing optional MycEvo YAML registry.
    """
    if (output_dir is None) == (mycevo_workspace is None):
        raise ValueError("choose one output directory or MycEvo workspace")
    selected = output_dir if output_dir is not None else mycevo_workspace
    assert selected is not None
    destination = _authorized_destination(Path(selected), allowed_destination_roots)
    root = Path(pack_dir).expanduser().resolve()
    if destination.is_relative_to(root):
        raise DestinationNotAuthorizedError("export the candidate outside the evidence pack")
    if type(min_cell_count) is not int or min_cell_count < 1:
        raise ValueError("min_cell_count must be a positive integer")

    pack, digest, error = _load_pack(root)
    boundary = {"promotion_performed": False, "safety": SAFETY_DECLARATION}
    if error or pack is None or digest is None or pack.get("schema") != PACK_SCHEMA_V2:
        return {**boundary, "status": "blocked", "reason": "redacted_export_requires_valid_v2_pack"}
    # The public replay entry point persists per-sample details and a task ledger.
    # Use the same verification primitives without writing anything to the source.
    signature = verify_signature(
        root / SIGNATURE_NAME, pack, digest, trusted_keys=trusted_keys or (), trusted_keys_dir=trusted_keys_dir,
    )
    signature_status = signature["signature_status"]
    result = {**boundary, "signature_status": signature_status}
    if signature_status != "verified" and (signature_status != "unsigned" or require_signature):
        reason = "signature_required" if signature_status == "unsigned" else signature_status
        return {**result, "status": "blocked", "reason": reason}

    replay = recompute_pack(root, pack, signature)
    if replay["evidence_status"] != "verified":
        return {**result, "status": "blocked", "reason": "evidence_replay_failed"}
    candidate_path = pack["rule_candidate_path"]
    candidate_digest = pack["hashes"][candidate_path]
    rule = read_verified_candidate(root, {
        "evidence_status": replay["evidence_status"],
        "rule_candidate_path": candidate_path,
        "rule_candidate_sha256": candidate_digest,
    })
    gate = pack.get("gate_version")
    candidate = {
        **result,
        "schema_version": "smartmoney_cub_mycevo_candidate.v2",
        "status": "pending validation",
        "candidate_hash": _public_digest(rule.get("candidate_hash")) or candidate_digest,
        "parent_hash": _public_digest(rule.get("parent_hash")),
        "pack_schema": PACK_SCHEMA_V2,
        "pack_digest": digest.lower(),
        "signer_key_id": _public_digest(signature["signer_fingerprint"]),
        "gate_version": gate if isinstance(gate, str) and _GATE_VERSION.fullmatch(gate) else None,
        "promotion_eligible": replay.get("promotion_eligible") is True,
        "shadow_summary": _redact_shadow(pack.get("shadow_summary"), min_cell_count),
        "aggregate_metrics": _redact_metrics(pack.get("aggregate_metrics"), replay["calibration"], min_cell_count),
        "redaction_policy_version": "v1",
    }
    _audit_redacted_tree(candidate, min_cell_count)
    content = canonical_bytes(candidate)
    candidate_id = "smcub-v2-" + hashlib.sha256(content).hexdigest()
    relative = Path(".")
    files = {"candidate.json": content}
    if mycevo_workspace is None:
        _publish_redacted(destination, files)
    else:
        relative = Path(".mycevo") / "runs" / candidate_id
        target = _redacted_workspace_artifact(destination, relative.as_posix())
        config, registry, lock = (
            _redacted_workspace_artifact(destination, name)
            for name in (".mycevo/config.yaml", "registry/knowledge.yaml", ".mycevo/smcub-bridge.sqlite3")
        )
        if any(path.is_relative_to(root) for path in (target, config, registry, lock)):
            raise DestinationNotAuthorizedError("export the candidate outside the evidence pack")
        entry = {
            "id": candidate_id,
            "title": "Smartmoney-Cub redacted review candidate",
            "category": "read-only review",
            "source_project": "smartmoney-cub",
            "path": (relative / "candidate.json").as_posix(),
            "evidence_refs": [(relative / "candidate.json").as_posix()],
            "status": candidate["status"],
            "verification": "Smartmoney-Cub evidence replay completed. Human review is required.",
            **boundary,
        }
        with _workspace_registry(config, registry, lock) as (yaml, original, data, items):
            existing = next((item for item in items if item.get("id") == candidate_id), None)
            entry["updated_at"] = (
                existing.get("updated_at") if existing is not None
                else datetime.now(timezone.utc).isoformat(timespec="seconds")
            )
            if not isinstance(entry["updated_at"], str):
                raise ValueError("existing MycEvo registry candidate is missing its update timestamp")
            _audit_redacted_tree(entry, min_cell_count)
            if existing is not None and existing != entry:
                raise ValueError("existing MycEvo registry candidate differs from the redacted export")
            _publish_redacted(target, files)
            if existing is None:
                _append_workspace_candidate(yaml, registry, original, data, items, entry)
    return {**candidate, "candidate_id": candidate_id, "candidate": (relative / "candidate.json").as_posix()}


def _authorized_destination(destination: Path, roots: Sequence[Path]) -> Path:
    try:
        target = destination.expanduser().resolve()
        if any(target.is_relative_to(Path(root).expanduser().resolve()) for root in roots):
            return target
    except (OSError, RuntimeError, ValueError):
        raise DestinationNotAuthorizedError("cannot resolve MycEvo destination authorization") from None
    raise DestinationNotAuthorizedError("MycEvo destination is outside the allowed roots")


def _redacted_workspace_artifact(workspace: Path, path: str) -> Path:
    try:
        return scoped_artifact(workspace, path)
    except ValueError:
        raise DestinationNotAuthorizedError("MycEvo workspace artifacts cannot use symlinks") from None


def _public_digest(value: object) -> str | None:
    return value if isinstance(value, str) and SHA256_RE.fullmatch(value) else None


def _small_cell_count(value: object, minimum: int) -> bool:
    return type(value) is not int or value < minimum


def _json_objects(tree: object) -> Iterator[dict[str, Any]]:
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            yield node
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def _has_small_cell(node: dict, minimum: int) -> bool:
    if any(
        _small_cell_count(value, minimum)
        for key, value in node.items()
        if key in _CELL_COUNTS or key.endswith(("_sample_count", "_cell_count", "_denominator"))
    ):
        return True
    total = node.get("total_sample_count")
    effective = node.get("effective_sample_count")
    return type(total) is int and type(effective) is int and (
        effective > total or 0 < total - effective < minimum
    )


def _redact_metrics(supplied: object, calibration: dict, minimum: int) -> dict[str, Any]:
    source = calibration if supplied is None else supplied
    if (
        not isinstance(source, dict)
        or not _METRIC_DENOMINATORS.intersection(source)
        or any(_has_small_cell(node, minimum) for node in _json_objects([calibration, source]))
    ):
        # Drop totals as well, since totals plus other cells can reveal a small cell.
        return {"suppressed_small_cell": True}
    return {
        **{key: source[key] for key in _AGGREGATE_COUNTS if key in source},
        **{key: source[key] for key in _AGGREGATE_RATES if finite_number(source.get(key)) and 0 <= source[key] <= 1},
        **{key: source[key] for key in _AGGREGATE_LOSSES if finite_number(source.get(key)) and source[key] >= 0},
    }


def _redact_shadow(source: object, minimum: int) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {}
    observed = ("aligned_event_count", "trading_days_observed")
    violations = source.get("hard_violation_count")
    if (
        any(_small_cell_count(source.get(key), minimum) for key in observed)
        or (violations is not None and (type(violations) is not int or (violations != 0 and violations < minimum)))
    ):
        return {"suppressed_small_cell": True}
    summary = {key: source[key] for key in observed}
    if violations is not None:
        summary["hard_violation_count"] = violations
    drift = source.get("drift_status")
    if isinstance(drift, str) and drift in _DRIFT_STATES:
        summary["drift_status"] = drift
    return summary


def _audit_redacted_tree(tree: dict[str, Any], minimum: int) -> None:
    for node in _json_objects(tree):
        if _REDACTION_FORBIDDEN_KEYS.intersection(node):
            raise ValueError("MycEvo redaction audit found a forbidden field")
        if _has_small_cell(node, minimum):
            raise ValueError("MycEvo redaction audit found a small cell")


def _publish_redacted(target: Path, files: dict[str, bytes]) -> None:
    if target.is_dir() and {path.name for path in target.iterdir()} - files.keys():
        raise ValueError("candidate export target contains unexpected files")
    for filename in files:
        _redacted_workspace_artifact(target, filename)
    try:
        _publish(target, files)
    except OSError as exc:
        # A concurrent identical export may have won the directory rename.
        if exc.errno not in (EEXIST, ENOTEMPTY):
            raise
        _publish(target, files)


def export_mycevo_candidate(
    pack_dir: str | Path,
    *,
    output_dir: str | Path | None = None,
    mycevo_workspace: str | Path | None = None,
    trusted_keys: list[str | Path] | None = None,
    trusted_keys_dir: str | Path | None = None,
    require_signature: bool = False,
) -> dict[str, Any]:
    if (output_dir is None) == (mycevo_workspace is None):
        raise ValueError("choose one output directory or MycEvo workspace")
    pack = Path(pack_dir).expanduser().resolve()
    replay = replay_evidence_pack(
        pack, trusted_keys=trusted_keys, trusted_keys_dir=trusted_keys_dir, require_signature=require_signature,
    )
    result = {
        "execution_id": replay["execution_id"],
        "signature_status": replay["signature_status"],
        "signer_fingerprint": replay["signer_fingerprint"],
        "evidence_status": replay["evidence_status"],
        "promotion_performed": False,
        "champion_mutated": False,
        "safety": SAFETY_DECLARATION,
    }
    if replay.get("schema") == REPLAY_SCHEMA_V2:
        return {**result, "status": "blocked", "reason": "mycevo_v2_not_enabled_in_phase1"}
    if replay["evidence_status"] != "verified":
        return {
            **result, "status": "blocked", "reason": "evidence_replay_failed",
            "result_mismatches": replay["result_mismatches"], "hash_mismatches": replay["hash_mismatches"],
        }
    rule = read_verified_candidate(pack, replay)
    if not isinstance(rule.get("rule_id"), str) or not rule["rule_id"].strip():
        raise ValueError("the verified rule candidate needs a rule_id")
    candidate_id = f"smcub-{replay['execution_id']}-{replay['pack_sha256'][:12]}"
    if mycevo_workspace is None:
        assert output_dir is not None
        target = Path(output_dir).expanduser().resolve()
        if target.is_relative_to(pack):
            raise ValueError("export the candidate outside the evidence pack")
        payloads = _candidate_payloads(target, Path("."), candidate_id, rule, replay)
        _publish(target, payloads)
        relative = Path(".")
    else:
        workspace = Path(mycevo_workspace).expanduser().resolve()
        relative = Path(".mycevo") / "runs" / candidate_id
        target = scoped_artifact(workspace, relative.as_posix())
        if target.is_relative_to(pack):
            raise ValueError("export the candidate outside the evidence pack")
        _register_in_workspace(workspace, target, relative, candidate_id, rule, replay)
    return {
        **result,
        "status": "pending validation",
        "candidate_id": candidate_id,
        "candidate": (relative / "candidate.json").as_posix(),
        "evidence": (relative / "evidence.json").as_posix(),
        "provenance": (relative / "run.json").as_posix(),
        "metrics": replay["metrics"],
    }


def _candidate_payloads(
    target: Path, relative: Path, candidate_id: str, rule: dict[str, Any], replay: dict[str, Any]
) -> dict[str, bytes]:
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    previous_run = scoped_artifact(target, "run.json")
    if previous_run.is_file():
        try:
            previous = json.loads(previous_run.read_bytes())
            created_at = datetime.fromisoformat(previous["created_at"]).isoformat(timespec="seconds")
        except (KeyError, TypeError, ValueError):
            raise ValueError("existing MycEvo run has invalid provenance") from None
    public_provenance = {
        "source": "Smartmoney-Cub",
        "execution_id": replay["execution_id"],
        "pack_sha256": replay["pack_sha256"],
        "rule_candidate_sha256": replay["rule_candidate_sha256"],
        "signature_status": replay["signature_status"],
        "signer_fingerprint": replay["signer_fingerprint"],
        "signer": replay["signer"],
        "safety": SAFETY_DECLARATION,
    }
    boundary = {"human_promotion_required": True, "promotion_performed": False, "safety": SAFETY_DECLARATION}
    facts = {
        "schema": "smartmoney_cub_mycevo_evidence.v1",
        **public_provenance,
        **boundary,
        "evidence_status": replay["evidence_status"],
        "horizon": replay["horizon"],
        "metrics": replay["metrics"],
        "samples": replay["samples"],
    }
    candidate = {
        "id": candidate_id,
        "title": rule.get("title") if isinstance(rule.get("title"), str) and rule["title"].strip() else rule["rule_id"],
        "category": "read-only review",
        "path": (relative / "candidate.json").as_posix(),
        "source_project": "smartmoney-cub",
        "status": "pending validation",
        "verification": "Smartmoney-Cub evidence replay completed. Human review is required.",
        "evidence_refs": [(relative / "evidence.json").as_posix(), (relative / "artifact_manifest.json").as_posix()],
        "updated_at": created_at,
        "provenance": public_provenance,
        "rule": {
            **{
                field: rule[field] for field in ("rule_id", "family", "hypothesis", "proposal", "why_proposed")
                if isinstance(rule.get(field), str)
            },
            "candidate_role": "challenger",
        },
        **boundary,
    }
    files = {"candidate.json": canonical_bytes(candidate), "evidence.json": canonical_bytes(facts)}
    artifacts = [
        {"role": "output", "path": (relative / name).as_posix(), "sha256": hashlib.sha256(content).hexdigest()}
        for name, content in files.items()
    ]
    files["run.json"] = canonical_bytes({
        "schema": "mycevo.run.v1",
        "run_id": candidate_id,
        "label": "Smartmoney-Cub candidate export",
        "created_at": created_at,
        "command": ["smcub", "export-mycevo-candidate"],
        "workspace": ".",
        "environment_summary": {},
        "input_hashes": {"evidence_pack.json": replay["pack_sha256"]},
        "output_hashes": {artifact["path"]: artifact["sha256"] for artifact in artifacts},
        **public_provenance,
        **boundary,
    })
    files["artifact_manifest.json"] = canonical_bytes({
        "schema": "mycevo.artifact_manifest.v1", "run_id": candidate_id, "artifacts": artifacts,
        "safety": SAFETY_DECLARATION,
    })
    files["decision_record.json"] = canonical_bytes({
        "schema": "mycevo.decision_record.v1", "run_id": candidate_id,
        "decision": {"status": "pending validation", **boundary}, "created_at": created_at,
        "safety": SAFETY_DECLARATION,
    })
    return files


def _publish(target: Path, files: dict[str, bytes]) -> None:
    if target.is_dir() and any(target.iterdir()):
        if all(scoped_artifact(target, name).is_file() and (target / name).read_bytes() == data for name, data in files.items()):
            return
        raise ValueError("candidate export target contains different files")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".candidate-") as scratch:
        staged = Path(scratch)
        for filename, data in files.items():
            (staged / filename).write_bytes(data)
        os.replace(staged, target)


def _register_in_workspace(
    workspace: Path,
    target: Path,
    relative: Path,
    candidate_id: str,
    rule: dict[str, Any],
    replay: dict[str, Any],
) -> None:
    config = scoped_artifact(workspace, ".mycevo/config.yaml")
    registry = scoped_artifact(workspace, "registry/knowledge.yaml")
    lock_path = scoped_artifact(workspace, ".mycevo/smcub-bridge.sqlite3")
    with _workspace_registry(config, registry, lock_path) as (yaml, original, data, items):
        payloads = _candidate_payloads(target, relative, candidate_id, rule, replay)
        _publish(target, payloads)
        if any(item.get("id") == candidate_id for item in items):
            return
        _append_workspace_candidate(yaml, registry, original, data, items, json.loads(payloads["candidate.json"]))


@contextmanager
def _workspace_registry(config: Path, registry: Path, lock_path: Path):
    try:
        import yaml
    except ModuleNotFoundError:
        raise ValueError("workspace registration requires the mycevo extra") from None
    if not config.is_file() or not registry.is_file():
        raise ValueError("initialize the destination with mycevo init first")
    try:
        meta = yaml.safe_load(config.read_bytes())
    except yaml.YAMLError:
        raise ValueError("invalid MycEvo workspace configuration") from None
    if not isinstance(meta, dict) or meta.get("product") != "MycEvo" or meta.get("version") != 1:
        raise ValueError("unrecognized MycEvo workspace format")
    with closing(sqlite3.connect(lock_path, timeout=15)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        original = registry.read_bytes()
        try:
            data = yaml.safe_load(original)
        except yaml.YAMLError:
            raise ValueError("invalid MycEvo knowledge registry") from None
        items = data.get("knowledge") if isinstance(data, dict) and data.get("version") == 1 else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("unrecognized MycEvo knowledge registry format")
        yield yaml, original, data, items


def _append_workspace_candidate(
    yaml: Any, registry: Path, original: bytes, data: dict, items: list[dict], entry: dict
) -> None:
    items.append(entry)
    if registry.read_bytes() != original:
        raise ValueError("MycEvo registry changed during export. Retry to register the saved candidate.")
    atomic_write_bytes(registry, yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8"))
