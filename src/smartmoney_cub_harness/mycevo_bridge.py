"""Export verified Smartmoney-Cub evidence as a pending MycEvo candidate."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from smartmoney_cub_harness.evidence_pack import read_verified_candidate, replay_evidence_pack
from smartmoney_cub_harness.evidence_pack_v2 import REPLAY_SCHEMA_V2
from smartmoney_cub_harness.evidence_signing import canonical_bytes
from smartmoney_cub_harness.local_files import atomic_write_bytes, scoped_artifact
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION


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
    try:
        import yaml
    except ModuleNotFoundError:
        raise ValueError("workspace registration requires the mycevo extra") from None
    config = scoped_artifact(workspace, ".mycevo/config.yaml")
    registry = scoped_artifact(workspace, "registry/knowledge.yaml")
    if not config.is_file() or not registry.is_file():
        raise ValueError("initialize the destination with mycevo init first")
    try:
        meta = yaml.safe_load(config.read_bytes())
    except yaml.YAMLError:
        raise ValueError("invalid MycEvo workspace configuration") from None
    if not isinstance(meta, dict) or meta.get("product") != "MycEvo" or meta.get("version") != 1:
        raise ValueError("unrecognized MycEvo workspace format")
    lock_path = scoped_artifact(workspace, ".mycevo/smcub-bridge.sqlite3")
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
        payloads = _candidate_payloads(target, relative, candidate_id, rule, replay)
        _publish(target, payloads)
        if any(item.get("id") == candidate_id for item in items):
            return
        items.append(json.loads(payloads["candidate.json"]))
        if registry.read_bytes() != original:
            raise ValueError("MycEvo registry changed during export. Retry to register the saved candidate.")
        atomic_write_bytes(registry, yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8"))
