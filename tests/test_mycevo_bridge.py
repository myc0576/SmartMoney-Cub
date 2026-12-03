from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.mycevo_bridge import export_mycevo_candidate
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from test_evidence_signing import signed_pack


def test_portable_candidate_uses_verified_rule_and_provenance(
    tmp_path: Path, signed_pack: tuple[Path, Path, Path],
) -> None:
    pack, _, public = signed_pack
    dest = tmp_path / "export"
    result = export_mycevo_candidate(pack, output_dir=dest, trusted_keys=[public], require_signature=True)
    assert result["signature_status"] == "verified"
    assert result["promotion_performed"] is False
    rule = json.loads((dest / result["candidate"]).read_bytes())
    evidence = json.loads((dest / result["evidence"]).read_bytes())
    provenance = json.loads((dest / result["provenance"]).read_bytes())
    decision = json.loads((dest / "decision_record.json").read_bytes())
    manifest = json.loads((dest / "artifact_manifest.json").read_bytes())
    assert rule["status"] == "pending validation"
    assert rule["rule"]["candidate_role"] == "challenger"
    assert rule["rule"]["rule_id"] == "toy-rule"
    assert evidence["metrics"]["sample_count"] == 1
    assert evidence["execution_id"] == provenance["execution_id"] == result["execution_id"]
    assert evidence["safety"] == provenance["safety"] == SAFETY_DECLARATION
    assert decision["decision"]["promotion_performed"] is False
    assert decision["decision"]["human_promotion_required"] is True
    assert provenance["schema"] == "mycevo.run.v1"
    for entry in manifest["artifacts"]:
        assert hashlib.sha256((dest / entry["path"]).read_bytes()).hexdigest() == entry["sha256"]
    assert sorted(path.name for path in dest.iterdir()) == [
        "artifact_manifest.json", "candidate.json", "decision_record.json", "evidence.json", "run.json",
    ]
    assert export_mycevo_candidate(pack, output_dir=dest, trusted_keys=[public]) == result


def test_untrusted_evidence_refuses_export(
    tmp_path: Path, signed_pack: tuple[Path, Path, Path], capsys: pytest.CaptureFixture,
) -> None:
    pack, _, _ = signed_pack
    dest = tmp_path / "must-not-exist"
    assert main(["export-mycevo-candidate", str(pack), "--output-dir", str(dest), "--require-signature"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["signature_status"] == "untrusted_key"
    assert result["promotion_performed"] is False
    assert not dest.exists()


def test_workspace_registration_is_idempotent_and_preserves_existing_candidates(
    tmp_path: Path, signed_pack: tuple[Path, Path, Path],
) -> None:
    pack, _, public = signed_pack
    workspace = tmp_path / "mycevo-local"
    (workspace / ".mycevo").mkdir(parents=True)
    (workspace / ".mycevo/config.yaml").write_text("version: 1\nproduct: MycEvo\n")
    (workspace / "registry").mkdir()
    registry = workspace / "registry/knowledge.yaml"
    existing = {"id": "existing", "title": "Local candidate", "status": "pending validation"}
    registry.write_text(yaml.safe_dump({"version": 1, "knowledge": [existing]}))
    result = export_mycevo_candidate(pack, mycevo_workspace=workspace, trusted_keys=[public])
    assert export_mycevo_candidate(pack, mycevo_workspace=workspace, trusted_keys=[public]) == result
    items = yaml.safe_load(registry.read_bytes())["knowledge"]
    assert len(items) == 2
    assert items[0] == existing
    assert items[1]["id"] == result["candidate_id"]
    assert items[1]["status"] == "pending validation"
    assert items[1]["promotion_performed"] is False
    assert all((workspace / ref).is_file() for ref in items[1]["evidence_refs"])


@pytest.mark.skipif(not os.environ.get("MYCEVO_LAB01_CLI"), reason="set MYCEVO_LAB01_CLI to a local MycEvo checkout CLI")
def test_real_mycevo_recalls_candidate_and_records_hashes(
    tmp_path: Path, signed_pack: tuple[Path, Path, Path], capsys: pytest.CaptureFixture,
) -> None:
    pack, _, public = signed_pack
    workspace = tmp_path / "mycevo"
    cli = [os.environ["MYCEVO_LAB01_CLI"], "--root", str(workspace)]
    env = dict(os.environ, MYCEVO_USER_ROOT=str(tmp_path / "user"), MYCEVO_DATA_ROOT=str(tmp_path))
    env.pop("PYTHONPATH", None)

    def mycevo(*args: str, expected: int = 0) -> dict:
        child = subprocess.run(cli + list(args), env=env, text=True, capture_output=True, timeout=60)
        assert child.returncode == expected, child.stdout + child.stderr
        return json.loads(child.stdout)

    assert mycevo("init", "--json")["ok"]
    assert main([
        "export-mycevo-candidate", str(pack), "--mycevo-workspace", str(workspace),
        "--trusted-key", str(public), "--require-signature",
    ]) == 0
    exported = json.loads(capsys.readouterr().out)
    validated = mycevo("registry", "validate")
    assert validated["ok"] and validated["warnings"] == []
    found = mycevo("recall", "--query", "toy-rule", "--json")
    candidate = next(row for row in found["results"] if row["id"] == exported["candidate_id"])
    assert candidate["status"] == "pending validation"
    actual_provenance = mycevo(
        "provenance", "--label", "smcub-bridge-test", "--input", str(workspace / exported["candidate"]),
        "--input", str(workspace / exported["evidence"]),
    )
    assert actual_provenance["artifact_count"] == 2
    recorded = json.loads((Path(actual_provenance["run_dir"]) / "artifact_manifest.json").read_bytes())
    for entry in recorded["artifacts"]:
        assert entry["sha256"] == hashlib.sha256(Path(entry["path"]).read_bytes()).hexdigest()
    guard = mycevo("evolve", "promote", "--workflow-id", exported["candidate_id"], expected=2)
    assert guard["status"] == "human_confirmation_required"
    assert exported["signature_status"] == "verified"
    assert exported["promotion_performed"] is False
