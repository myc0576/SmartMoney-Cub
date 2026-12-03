from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from smartmoney_cub_harness import evidence_pack_v2
from smartmoney_cub_harness.evidence_signing import (
    SIGNATURE_NAME,
    PackSigner,
    canonical_bytes,
    valid_signing_metadata,
    verify_signature,
)
from smartmoney_cub_harness.evaluator import evaluate_decision
from smartmoney_cub_harness.local_files import atomic_write_bytes, scoped_artifact
from smartmoney_cub_harness.manifest import validate_run_manifest
from smartmoney_cub_harness.registry import promotion_blockers
from smartmoney_cub_harness.safety import is_relative_artifact_path, safety_envelope, valid_execution_id
from smartmoney_cub_harness.schemas import EVIDENCE_PACK_SCHEMA, EVIDENCE_REPLAY_SCHEMA, SAFETY_DECLARATION
from smartmoney_cub_harness.task_ledger import Task, TaskLedger

PACK_MANIFEST_NAME = "evidence_pack.json"
PACK_SEAL_NAME = "evidence_pack.sha256"
METRIC_FIELDS = {
    "sample_count",
    "false_alert_rate",
    "missed_opportunity_rate",
    "future_leakage_count",
    "risk_contract_violation_rate",
}
SAMPLE_FIELDS = {
    "sample_id",
    "paths",
    "manifest_validation",
    "evaluation_grade",
    "failed",
    "safety",
}
EVALUATION_GRADES = {
    "missed_opportunity",
    "true_silent",
    "not_evaluated",
    "invalid",
    "false_alert",
    "useful_alert",
}


def _write_frozen(path: Path, payload: dict[str, Any]) -> str:
    frozen = safety_envelope(payload)
    frozen["safety"] = SAFETY_DECLARATION
    content = canonical_bytes(frozen)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def _json_object(content: bytes) -> dict[str, Any]:
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def _read_json(path: Path) -> dict[str, Any]:
    return _json_object(path.read_bytes())


def _stable_sample_id(manifest: dict[str, Any], index: int) -> str:
    run_id = str(manifest.get("run_id") or f"sample-{index + 1}")
    safe = "".join(character if character.isalnum() or character in "-_" else "-" for character in run_id)
    return safe.strip("-") or f"sample-{index + 1}"


def _review_status(failure_count: int, trailing_failures: int, metrics: dict[str, Any]) -> str:
    if trailing_failures >= 3:
        return "blocked"
    if failure_count:
        return "pending_review"
    return "challenger" if promotion_blockers(metrics) else "ready_for_review"


def _write_replay_report(root: Path, report: dict[str, Any]) -> dict[str, Any]:
    if root.is_dir():
        atomic_write_bytes(root / "replay_report.json", canonical_bytes(report))
    return report


def _pending_replay(reason: str) -> dict[str, Any]:
    return safety_envelope(
        {
            "schema": EVIDENCE_REPLAY_SCHEMA,
            "evidence_status": "pending_review",
            "hash_mismatches": [],
            "result_mismatches": [reason],
            "metrics": {
                "sample_count": 0,
                "false_alert_rate": 0.0,
                "missed_opportunity_rate": 0.0,
                "future_leakage_count": 0,
                "risk_contract_violation_rate": 0.0,
            },
            "failure_count": 0,
            "trailing_consecutive_failure_count": 0,
            "samples": [],
            "promotion_gate": {
                "eligible_for_human_review": False,
                "human_confirmation_required": True,
                "champion_mutated": False,
                "core_rules_mutated": False,
            },
        }
    )


def _pack_validation_errors(pack: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    required_fields = {
        "schema",
        "horizon",
        "rule_candidate_path",
        "samples",
        "hashes",
        "metrics",
        "failure_count",
        "trailing_consecutive_failure_count",
        "review_status",
        "promotion_gate",
        "safety",
    }
    if set(pack) - {"execution_id", "signing"} != required_fields:
        errors.append("fields")
    if "execution_id" in pack and not valid_execution_id(pack["execution_id"]):
        errors.append("execution_id")
    if "signing" in pack and not valid_signing_metadata(pack["signing"]):
        errors.append("signing")
    if pack.get("schema") != EVIDENCE_PACK_SCHEMA:
        errors.append("schema")
    if pack.get("safety") != SAFETY_DECLARATION:
        errors.append("safety")
    if pack.get("horizon") not in ("d1", "d3"):
        errors.append("horizon")

    rule_path = pack.get("rule_candidate_path")
    if not is_relative_artifact_path(rule_path):
        errors.append("rule_candidate_path")

    samples = pack.get("samples")
    hashes = pack.get("hashes")
    expected_hash_paths: set[str] = {rule_path} if isinstance(rule_path, str) else set()
    sample_ids: set[str] = set()
    if not isinstance(samples, list) or not samples:
        errors.append("samples")
        samples = []
    for sample in samples:
        if not isinstance(sample, dict):
            errors.append("sample")
            continue
        if set(sample) - {"execution_id", "parent_execution_id"} != SAMPLE_FIELDS:
            errors.append("sample_fields")
        for field in ("execution_id", "parent_execution_id"):
            if field in sample and not valid_execution_id(sample[field]):
                errors.append(field)
        sample_id = sample.get("sample_id")
        if (
            not isinstance(sample_id, str)
            or not sample_id
            or sample_id in sample_ids
            or any(not (character.isalnum() or character in "-_") for character in sample_id)
        ):
            errors.append("sample_id")
            continue
        sample_ids.add(sample_id)
        if sample.get("safety") != SAFETY_DECLARATION or not isinstance(sample.get("failed"), bool):
            errors.append("sample_contract")
        if not isinstance(sample.get("evaluation_grade"), str) or sample["evaluation_grade"] not in EVALUATION_GRADES:
            errors.append("evaluation_grade")
        manifest_validation = sample.get("manifest_validation")
        if not (
            isinstance(manifest_validation, dict)
            and set(manifest_validation) == {"ok", "errors", "warnings", "source_count", "safety"}
            and isinstance(manifest_validation.get("ok"), bool)
            and isinstance(manifest_validation.get("errors"), list)
            and all(isinstance(item, str) for item in manifest_validation.get("errors", []))
            and isinstance(manifest_validation.get("warnings"), list)
            and all(isinstance(item, str) for item in manifest_validation.get("warnings", []))
            and isinstance(manifest_validation.get("source_count"), int)
            and not isinstance(manifest_validation.get("source_count"), bool)
            and manifest_validation.get("source_count", -1) >= 0
            and manifest_validation.get("safety") == SAFETY_DECLARATION
        ):
            errors.append("manifest_validation")
        paths = sample.get("paths")
        if not isinstance(paths, dict) or set(paths) != {"manifest", "decision", "outcome", "evaluation"}:
            errors.append("sample_paths")
            continue
        prefix = f"samples/{sample_id}/"
        for path in paths.values():
            if not is_relative_artifact_path(path) or not str(path).startswith(prefix):
                errors.append("sample_path")
            elif isinstance(path, str):
                expected_hash_paths.add(path)

    if not isinstance(hashes, dict):
        errors.append("hashes")
        hashes = {}
    for path, digest in hashes.items():
        if not is_relative_artifact_path(path):
            errors.append("hash_path")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
            errors.append("hash_digest")
    if set(hashes) != expected_hash_paths:
        errors.append("hash_inventory_mismatch")

    metrics = pack.get("metrics")
    if not isinstance(metrics, dict) or set(metrics) != METRIC_FIELDS:
        errors.append("metrics")
    else:
        sample_count = metrics.get("sample_count")
        if (
            not isinstance(sample_count, int)
            or isinstance(sample_count, bool)
            or sample_count != len(samples)
        ):
            errors.append("sample_count")
        future_leakage_count = metrics.get("future_leakage_count")
        if (
            not isinstance(future_leakage_count, int)
            or isinstance(future_leakage_count, bool)
            or future_leakage_count < 0
        ):
            errors.append("metrics")
        for field in ("false_alert_rate", "missed_opportunity_rate", "risk_contract_violation_rate"):
            value = metrics.get(field)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
                errors.append("metrics")
    for field in ("failure_count", "trailing_consecutive_failure_count"):
        value = pack.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(field)
    if pack.get("review_status") not in ("challenger", "ready_for_review", "pending_review", "blocked"):
        errors.append("review_status")
    gate = pack.get("promotion_gate")
    if not (
        isinstance(gate, dict)
        and set(gate)
        == {
            "eligible_for_human_review",
            "human_confirmation_required",
            "champion_mutated",
            "core_rules_mutated",
        }
        and isinstance(gate.get("eligible_for_human_review"), bool)
        and gate.get("human_confirmation_required") is True
        and gate.get("champion_mutated") is False
        and gate.get("core_rules_mutated") is False
    ):
        errors.append("promotion_gate")
    return list(dict.fromkeys(errors))


def build_evidence_pack(
    output_dir: str | Path,
    sample_dirs: list[str | Path],
    rule_candidate: dict[str, Any] | str | Path,
    horizon: str = "d1",
    *,
    signing_key: str | Path | None = None,
    signer: str = "local signer",
    task_root: str | Path | None = None,
    pack_version: str = "v1",
) -> dict[str, Any]:
    if pack_version not in ("v1", "v2"):
        raise ValueError(evidence_pack_v2.SCHEMA_CONFLICT)
    freeze = _freeze_pack if pack_version == "v1" else evidence_pack_v2.freeze_pack
    output_path = Path(output_dir).expanduser().resolve()
    ledger = TaskLedger(task_root or output_path.parent)
    with ledger.start("build-evidence-pack") as task:
        with task.step("prepare_pack"):
            if not sample_dirs:
                raise ValueError("evidence pack requires at least one sample")
            if horizon not in ("d1", "d3"):
                raise ValueError("horizon must be d1 or d3")
            if signing_key is not None:
                key_path = Path(signing_key).expanduser()
                if key_path.resolve().is_relative_to(output_path) or key_path.absolute().is_relative_to(output_path):
                    raise ValueError("store the signing key outside the evidence directory")
            pack_signer = PackSigner.load(signing_key, signer) if signing_key is not None else None
            candidate = rule_candidate if isinstance(rule_candidate, dict) else _read_json(Path(rule_candidate))
            output_path.parent.mkdir(parents=True, exist_ok=True)
        task.checkpoint("inputs_validated", output_dir=ledger.display_path(output_path), horizon=horizon)
        with TemporaryDirectory(dir=output_path.parent, prefix=".evidence-") as scratch:
            staged = Path(scratch)
            pack = freeze(task, staged, sample_dirs, candidate, horizon, pack_signer)
            with task.step("seal_and_sign"):
                manifest = canonical_bytes(pack)
                digest = hashlib.sha256(manifest).hexdigest()
                (staged / PACK_MANIFEST_NAME).write_bytes(manifest)
                (staged / PACK_SEAL_NAME).write_text(digest + "\n", encoding="ascii")
                if pack_signer:
                    (staged / SIGNATURE_NAME).write_bytes(pack_signer.sign(manifest, digest))
            with task.step("publish"):
                _publish_pack(staged, output_path, pack)
        task.checkpoint("pack_written", output_dir=ledger.display_path(output_path), pack_sha256=digest)
        if pack["failure_count"]:
            task.mark(pack["review_status"], {"code": "sample_validation_failed", "count": pack["failure_count"]})
        return pack


def _publish_pack(staged: Path, output: Path, pack: dict[str, Any]) -> None:
    # A new directory can be published atomically. Serialize updates to earlier packs
    # and publish the new manifest only after all the files in its inventory are in place.
    lock_root = output.parent / "state" / "pack-build"
    lock_root.mkdir(parents=True, exist_ok=True)
    name_digest = hashlib.sha256(os.fsencode(output.name)).hexdigest()
    with closing(sqlite3.connect(lock_root / f"{name_digest}.sqlite3", timeout=15)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        if not output.exists():
            os.replace(staged, output)
            return
        for relative in [*pack["hashes"], PACK_SEAL_NAME, SIGNATURE_NAME, PACK_MANIFEST_NAME]:
            target = scoped_artifact(output, relative)
            source = staged / relative
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target, source.read_bytes())
            else:
                target.unlink(missing_ok=True)
        (output / "replay_report.json").unlink(missing_ok=True)


def _freeze_pack(
    task: Task,
    output_path: Path,
    sample_dirs: list[str | Path],
    rule_candidate: dict[str, Any],
    horizon: str,
    signer: PackSigner | None,
) -> dict[str, Any]:
    hashes: dict[str, str] = {}
    sample_records: list[dict[str, Any]] = []
    score_totals = {"false_alert": 0, "missed_opportunity": 0, "risk_contract_violation": 0}
    future_leakage_count = 0
    failures: list[bool] = []

    rule_path = "rule_candidate.json"
    with task.step("freeze_rule_candidate"):
        hashes[rule_path] = _write_frozen(output_path / rule_path, rule_candidate)

    used_ids: set[str] = set()
    for index, source_dir in enumerate(sample_dirs):
        with task.step(f"freeze_sample:{index + 1}") as step:
            source = Path(source_dir)
            manifest = _read_json(source / "run_manifest.json")
            decision = _read_json(source / "decision.json")
            identifiers = {
                field: manifest[field] for field in ("execution_id", "parent_execution_id")
                if valid_execution_id(manifest.get(field))
            }
            if any(field in decision and decision[field] != value for field, value in identifiers.items()):
                raise ValueError("sample decision execution ID does not match the manifest")
            outcome = _read_json(source / f"outcome_{horizon}.json")
            manifest_validation = validate_run_manifest(manifest)
            evaluation = evaluate_decision(decision, outcome)
            base_sample_id = _stable_sample_id(manifest, index)
            sample_id = base_sample_id
            suffix = index + 1
            while sample_id in used_ids:
                sample_id = f"{base_sample_id}-{suffix}"
                suffix += 1
            used_ids.add(sample_id)

            prefix = f"samples/{sample_id}"
            paths = {
                "manifest": f"{prefix}/run_manifest.json",
                "decision": f"{prefix}/decision.json",
                "outcome": f"{prefix}/outcome_{horizon}.json",
                "evaluation": f"{prefix}/evaluation.json",
            }
            frozen_payloads = {
                "manifest": manifest,
                "decision": decision,
                "outcome": outcome,
                "evaluation": evaluation,
            }
            for name, relative_path in paths.items():
                hashes[relative_path] = _write_frozen(output_path / relative_path, frozen_payloads[name])

            scores = evaluation.get("scores") or {}
            for score_name in score_totals:
                score_totals[score_name] += int(scores.get(score_name) or 0)
            future_leakage_count += sum(
                1 for error in manifest_validation.get("errors", []) if str(error).startswith("future_leakage:")
            )
            failed = not manifest_validation.get("ok") or evaluation.get("grade") in {"invalid", "not_evaluated"}
            failures.append(bool(failed))
            if failed:
                step.mark("pending_review", {
                    "code": "sample_validation_failed",
                    "errors": manifest_validation["errors"],
                    "grade": evaluation.get("grade"),
                })
            sample_records.append(
                safety_envelope(
                    {
                        "sample_id": sample_id,
                        **identifiers,
                        "paths": paths,
                        "manifest_validation": manifest_validation,
                        "evaluation_grade": evaluation.get("grade"),
                        "failed": bool(failed),
                    }
                )
            )

    sample_count = len(sample_records)
    metrics = {
        "sample_count": sample_count,
        "false_alert_rate": score_totals["false_alert"] / sample_count,
        "missed_opportunity_rate": score_totals["missed_opportunity"] / sample_count,
        "future_leakage_count": future_leakage_count,
        "risk_contract_violation_rate": score_totals["risk_contract_violation"] / sample_count,
    }
    trailing_failures = 0
    for failed in reversed(failures):
        if not failed:
            break
        trailing_failures += 1
    failure_count = sum(failures)
    review_status = _review_status(failure_count, trailing_failures, metrics)
    pack = safety_envelope(
        {
            "schema": EVIDENCE_PACK_SCHEMA,
            "execution_id": task.execution_id,
            "horizon": horizon,
            "rule_candidate_path": rule_path,
            "samples": sample_records,
            "hashes": hashes,
            "metrics": metrics,
            "failure_count": failure_count,
            "trailing_consecutive_failure_count": trailing_failures,
            "review_status": review_status,
            "promotion_gate": {
                "eligible_for_human_review": review_status == "ready_for_review",
                "human_confirmation_required": True,
                "champion_mutated": False,
                "core_rules_mutated": False,
            },
        }
    )
    if signer is not None:
        pack["signing"] = signer.metadata
    return pack


def _load_pack(root: Path) -> tuple[dict[str, Any] | None, str | None, str | None]:
    try:
        manifest_bytes = scoped_artifact(root, PACK_MANIFEST_NAME).read_bytes()
        seal = scoped_artifact(root, PACK_SEAL_NAME).read_text(encoding="ascii").strip()
    except UnicodeDecodeError:
        return None, None, "manifest_seal_malformed"
    except (OSError, ValueError):
        return None, None, "manifest_seal_missing"
    if re.fullmatch(r"[0-9a-fA-F]{64}", seal) is None:
        return None, None, "manifest_seal_malformed"
    if hashlib.sha256(manifest_bytes).hexdigest() != seal:
        return None, None, "manifest_seal_mismatch"
    try:
        pack = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "invalid_pack:malformed_json"
    if not isinstance(pack, dict):
        return None, None, "invalid_pack:not_an_object"
    if pack.get("schema") == evidence_pack_v2.PACK_SCHEMA_V2:
        return pack, seal, evidence_pack_v2.validate_pack(pack)
    if pack.get("schema") != EVIDENCE_PACK_SCHEMA:
        return pack, seal, evidence_pack_v2.SCHEMA_CONFLICT
    pack_errors = _pack_validation_errors(pack)
    if pack_errors:
        primary = "hash_inventory_mismatch" if "hash_inventory_mismatch" in pack_errors else pack_errors[0]
        return pack, seal, f"invalid_pack:{primary}"
    return pack, seal, None


def replay_evidence_pack(
    pack_dir: str | Path,
    *,
    trusted_keys: list[str | Path] | None = None,
    trusted_keys_dir: str | Path | None = None,
    require_signature: bool = False,
    task_root: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(pack_dir).expanduser().resolve()
    ledger = TaskLedger(task_root or root.parent)
    with ledger.start("replay-evidence-pack") as task:
        with task.step("validate_pack") as step:
            pack, digest, error = _load_pack(root)
            if error:
                step.mark("failed", {"code": "validation_failed", "reason": error})
            elif pack:
                execution_id = pack.get("execution_id") or str(uuid5(NAMESPACE_URL, f"smcub:legacy-pack:{digest}"))
                task.bind_execution(execution_id)
        task.checkpoint("pack_loaded", pack_dir=ledger.display_path(root), pack_sha256=digest)
        with task.step("verify_signature") as step:
            signature = verify_signature(
                root / SIGNATURE_NAME, pack, digest, trusted_keys=trusted_keys or (), trusted_keys_dir=trusted_keys_dir,
            )
            signature_status = signature["signature_status"]
            if signature_status in {"invalid_signature", "untrusted_key"}:
                reason = signature_status
            elif signature_status == "unsigned" and require_signature:
                reason = "signature_required"
            else:
                reason = None
            if reason is not None:
                step.mark("failed", {"code": "validation_failed", "reason": reason})
        is_v2 = pack is not None and pack.get("schema") == evidence_pack_v2.PACK_SCHEMA_V2
        if error or reason:
            report = _pending_replay(error or reason)
            if error == evidence_pack_v2.SCHEMA_CONFLICT:
                report.update(evidence_status="blocked", reason=error)
            if is_v2:
                report.update(
                    evidence_pack_v2.PREVIEW, schema=evidence_pack_v2.REPLAY_SCHEMA_V2,
                    evidence_status="blocked", reason=error or reason,
                )
        else:
            assert pack is not None
            if is_v2:
                report = evidence_pack_v2.recompute_pack(root, pack, signature)
            else:
                report = _recompute_pack(task, root, pack)
        report.update(
            **signature, execution_id=task.execution_id, task_id=task.task_id, pack_sha256=digest,
        )
        with task.step("write_report"):
            _write_replay_report(root, report)
        task.checkpoint("report_written", pack_dir=ledger.display_path(root), pack_sha256=digest)
        if report["evidence_status"] != "verified":
            task.mark(report["evidence_status"], {
                "code": "validation_failed",
                "hash_mismatches": report["hash_mismatches"],
                "result_mismatches": report["result_mismatches"],
                "failure_count": report["failure_count"],
            })
        return report


def _recompute_pack(task: Task, root: Path, pack: dict[str, Any]) -> dict[str, Any]:
    hash_mismatches: list[str] = []
    result_mismatches: list[str] = []
    contents: dict[str, bytes] = {}
    with task.step("verify_artifact_inventory") as step:
        for relative_path, expected_hash in pack["hashes"].items():
            try:
                artifact = scoped_artifact(root, relative_path)
                if artifact.is_file():
                    contents[relative_path] = artifact.read_bytes()
            except (ValueError, OSError):
                pass
            if relative_path not in contents or hashlib.sha256(contents[relative_path]).hexdigest() != expected_hash:
                hash_mismatches.append(relative_path)
        if hash_mismatches:
            step.mark("failed", {"code": "hash_mismatch", "paths": hash_mismatches})

    try:
        rule_candidate = _json_object(contents[pack["rule_candidate_path"]])
        if rule_candidate.get("safety") != SAFETY_DECLARATION:
            result_mismatches.append("safety:rule_candidate")
    except (KeyError, ValueError):
        result_mismatches.append("unreadable_rule_candidate")

    score_totals = {"false_alert": 0, "missed_opportunity": 0, "risk_contract_violation": 0}
    future_leakage_count = 0
    failures: list[bool] = []
    base_failures: list[bool] = []
    replayed_samples: list[dict[str, Any]] = []
    for sample in pack.get("samples") or []:
        sample_id = str(sample.get("sample_id") or "unknown")
        paths = sample.get("paths") or {}
        try:
            manifest = _json_object(contents[paths["manifest"]])
            decision = _json_object(contents[paths["decision"]])
            outcome = _json_object(contents[paths["outcome"]])
            frozen_evaluation = _json_object(contents[paths["evaluation"]])
            manifest_validation = validate_run_manifest(manifest)
            evaluation = evaluate_decision(decision, outcome)
            mismatched = False
            for field in ("execution_id", "parent_execution_id"):
                if sample.get(field) != manifest.get(field) or (field in decision and decision[field] != manifest.get(field)):
                    result_mismatches.append(f"{field}:{sample_id}")
                    mismatched = True
            for artifact_name, artifact_payload in (
                ("manifest", manifest),
                ("decision", decision),
                ("outcome", outcome),
                ("evaluation", frozen_evaluation),
            ):
                if artifact_payload.get("safety") != SAFETY_DECLARATION:
                    result_mismatches.append(f"safety:{sample_id}:{artifact_name}")
                    mismatched = True
            if safety_envelope(evaluation) != frozen_evaluation:
                result_mismatches.append(f"evaluation:{sample_id}")
                mismatched = True
            if manifest_validation != sample.get("manifest_validation"):
                result_mismatches.append(f"manifest_validation:{sample_id}")
                mismatched = True
            if evaluation.get("grade") != sample.get("evaluation_grade"):
                result_mismatches.append(f"evaluation_grade:{sample_id}")
                mismatched = True
            scores = evaluation.get("scores") or {}
            for score_name in score_totals:
                score_totals[score_name] += int(scores.get(score_name) or 0)
            future_leakage_count += sum(
                1 for error in manifest_validation.get("errors", []) if str(error).startswith("future_leakage:")
            )
            base_failed = (
                not manifest_validation.get("ok")
                or evaluation.get("grade") in {"invalid", "not_evaluated"}
            )
            if sample.get("failed") is not base_failed:
                result_mismatches.append(f"failed:{sample_id}")
                mismatched = True
            failed = base_failed or mismatched or any(
                str(path).startswith(f"samples/{sample_id}/") for path in hash_mismatches
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            result_mismatches.append(f"unreadable_sample:{sample_id}")
            base_failed = True
            failed = True
        base_failures.append(bool(base_failed))
        failures.append(bool(failed))
        identifiers = {field: sample[field] for field in ("execution_id", "parent_execution_id") if field in sample}
        replayed_samples.append(safety_envelope({"sample_id": sample_id, "failed": bool(failed), **identifiers}))

    sample_count = len(replayed_samples)
    if sample_count == 0:
        raise ValueError("evidence pack requires at least one sample")
    metrics = {
        "sample_count": sample_count,
        "false_alert_rate": score_totals["false_alert"] / sample_count,
        "missed_opportunity_rate": score_totals["missed_opportunity"] / sample_count,
        "future_leakage_count": future_leakage_count,
        "risk_contract_violation_rate": score_totals["risk_contract_violation"] / sample_count,
    }
    if metrics != pack.get("metrics"):
        result_mismatches.append("metrics")
    trailing_failures = 0
    for failed in reversed(failures):
        if not failed:
            break
        trailing_failures += 1
    failure_count = sum(failures)
    base_trailing_failures = 0
    for failed in reversed(base_failures):
        if not failed:
            break
        base_trailing_failures += 1
    base_failure_count = sum(base_failures)
    if base_failure_count != pack.get("failure_count"):
        result_mismatches.append("failure_count")
    if base_trailing_failures != pack.get("trailing_consecutive_failure_count"):
        result_mismatches.append("trailing_consecutive_failure_count")
    expected_review_status = _review_status(base_failure_count, base_trailing_failures, metrics)
    if pack.get("review_status") != expected_review_status:
        result_mismatches.append("review_status")
    expected_eligibility = expected_review_status == "ready_for_review"
    if pack.get("promotion_gate", {}).get("eligible_for_human_review") is not expected_eligibility:
        result_mismatches.append("promotion_gate.eligible_for_human_review")

    mismatched = bool(hash_mismatches or result_mismatches)
    if trailing_failures >= 3:
        evidence_status = "blocked"
    elif failure_count or mismatched:
        evidence_status = "pending_review"
    else:
        evidence_status = "verified"
    report = safety_envelope(
        {
            "schema": EVIDENCE_REPLAY_SCHEMA,
            "horizon": pack["horizon"],
            "rule_candidate_path": pack["rule_candidate_path"],
            "rule_candidate_sha256": pack["hashes"][pack["rule_candidate_path"]],
            "evidence_status": evidence_status,
            "hash_mismatches": hash_mismatches,
            "result_mismatches": result_mismatches,
            "metrics": metrics,
            "failure_count": failure_count,
            "trailing_consecutive_failure_count": trailing_failures,
            "samples": replayed_samples,
            "promotion_gate": {
                "eligible_for_human_review": (
                    evidence_status == "verified"
                    and failure_count == 0
                    and not promotion_blockers(metrics)
                ),
                "human_confirmation_required": True,
                "champion_mutated": False,
                "core_rules_mutated": False,
            },
        }
    )
    return report


def read_verified_candidate(pack_dir: Path, replay: dict[str, Any]) -> dict[str, Any]:
    if replay.get("evidence_status") != "verified":
        raise ValueError("candidate export requires verified evidence")
    candidate_path = scoped_artifact(pack_dir, replay["rule_candidate_path"])
    content = candidate_path.read_bytes()
    if hashlib.sha256(content).hexdigest() != replay["rule_candidate_sha256"]:
        raise ValueError("rule candidate changed after evidence replay")
    return _json_object(content)
