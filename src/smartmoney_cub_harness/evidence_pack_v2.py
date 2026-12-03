"""Frozen scoring-preview inventory and deterministic v2 replay."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from smartmoney_cub_harness.evaluator_v2 import evaluate_decision_v2, summarize_calibration
from smartmoney_cub_harness.evidence_signing import PackSigner, canonical_bytes, valid_signing_metadata
from smartmoney_cub_harness.local_files import scoped_artifact
from smartmoney_cub_harness.manifest import validate_run_manifest
from smartmoney_cub_harness.outcome_v2 import EVALUATOR_SCHEMA, OUTCOME_SCHEMA, PREVIEW_ONLY, VERSIONS, compute_outcome_v2
from smartmoney_cub_harness.safety import valid_execution_id
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.task_ledger import Task

PACK_SCHEMA_V2 = "smartmoney_cub_evidence_pack.v2"
REPLAY_SCHEMA_V2 = "smartmoney_cub_evidence_replay.v2"
SCHEMA_CONFLICT = "unsupported_or_conflicting_pack_schema"
PREVIEW = {
    "promotion_eligible": False, "promotion_eligibility_reason": PREVIEW_ONLY,
}
_REQUIRED_FILES = ("run_manifest.json", "decision.json", "outcome_v2.json", "evaluation_v2.json", "market_slice.json")
_BENCHMARK = "benchmark_slice.json"
_RULE = "rule_candidate.json"


def _versions_match(payload: dict) -> bool:
    return all(payload.get(key) == version for key, version in VERSIONS.items())


def validate_pack(pack: dict) -> str | None:
    """Return the manifest validation error, if any."""
    if not _versions_match(pack):
        return SCHEMA_CONFLICT
    samples = pack.get("samples")
    hashes = pack.get("hashes")
    if (
        pack.get("safety") != SAFETY_DECLARATION
        or pack.get("horizon") not in ("d1", "d3")
        or not isinstance(hashes, dict)
        or not isinstance(samples, list) or not samples
        or pack.get("rule_candidate_path") != _RULE
        or pack.get("promotion_eligible") is not False
        or pack.get("promotion_eligibility_reason") != PREVIEW["promotion_eligibility_reason"]
        or ("execution_id" in pack and not valid_execution_id(pack["execution_id"]))
        or ("signing" in pack and not valid_signing_metadata(pack["signing"]))
    ):
        return "invalid_pack:v2_manifest"
    inventory = {_RULE}
    ids = set()
    for sample in samples:
        if not isinstance(sample, dict):
            return "invalid_pack:v2_sample"
        if not _versions_match(sample):
            return SCHEMA_CONFLICT
        sample_id = sample.get("sample_id")
        if (
            not isinstance(sample_id, str) or not sample_id or sample_id in ids
            or not all(char.isalnum() or char in "-_" for char in sample_id)
            or type(sample.get("has_benchmark")) is not bool
            or sample.get("safety") != SAFETY_DECLARATION
        ):
            return "invalid_pack:v2_sample"
        ids.add(sample_id)
        inventory.update(_inventory(sample))
    if set(hashes) != inventory or any(
        not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in hashes.values()
    ):
        return "invalid_pack:hash_inventory_mismatch"
    return None


def _inventory(sample: dict) -> list[str]:
    files = (*_REQUIRED_FILES, _BENCHMARK) if sample["has_benchmark"] else _REQUIRED_FILES
    return [f'samples/{sample["sample_id"]}/{name}' for name in files]


def freeze_pack(
    task: Task, staged: Path, sample_dirs: list[str | Path], candidate: dict, horizon: str,
    signer: PackSigner | None,
) -> dict:
    from smartmoney_cub_harness.evidence_pack import _json_object, _read_json, _stable_sample_id

    hashes = {}

    def freeze(relative: str, content: bytes) -> None:
        target = staged / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        hashes[relative] = hashlib.sha256(content).hexdigest()

    freeze(_RULE, canonical_bytes({**candidate, "safety": SAFETY_DECLARATION}))
    samples: list[dict] = []
    used_ids: set[str] = set()
    calibration: list[dict] = []
    failure_count = 0
    signature_status = "signed_unverified" if signer is not None else "unsigned"
    for index, path in enumerate(sample_dirs):
        with task.step(f"freeze_sample:{index + 1}"):
            source = Path(path)
            manifest = _read_json(source / "run_manifest.json")
            decision = _read_json(source / "decision.json")
            outcome = _read_json(source / "outcome_v2.json")
            if outcome.get("schema") != OUTCOME_SCHEMA or not _versions_match(outcome) or outcome.get("horizon") != horizon:
                raise ValueError(SCHEMA_CONFLICT)
            if any(item.get("safety") != SAFETY_DECLARATION for item in (manifest, decision, outcome)):
                raise ValueError("invalid_artifact_safety")
            market_bytes = (source / "market_slice.json").read_bytes()
            benchmark_path = source / _BENCHMARK
            benchmark_bytes = benchmark_path.read_bytes() if benchmark_path.exists() else None
            expected = compute_outcome_v2(
                decision, _json_object(market_bytes), horizon=horizon, decision_asof=manifest["decision_time"],
                benchmark_slice=_json_object(benchmark_bytes) if benchmark_bytes is not None else None,
            )
            if canonical_bytes(outcome) != canonical_bytes(expected):
                raise ValueError("outcome_does_not_match_frozen_slices")
            validation = validate_run_manifest(manifest)
            if any(error.startswith("future_leakage:") for error in validation["errors"]):
                raise ValueError("future_leakage:manifest")
            evaluation = evaluate_decision_v2(decision, outcome, manifest, signature_status=signature_status)
            if not evaluation["process_quality"]["checks"]["zero_future_leakage"]:
                raise ValueError("invalid_decision_availability")
            base_id = _stable_sample_id(manifest, index)
            sample_id = base_id
            suffix = index + 1
            while sample_id in used_ids:
                sample_id = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(sample_id)
            sample = {
                "sample_id": sample_id, **VERSIONS,
                "has_benchmark": benchmark_bytes is not None, "safety": SAFETY_DECLARATION,
            }
            payloads = [
                canonical_bytes(manifest), canonical_bytes(decision), canonical_bytes(outcome),
                canonical_bytes(evaluation), market_bytes,
            ]
            if benchmark_bytes is not None:
                payloads.append(benchmark_bytes)
            for relative, content in zip(_inventory(sample), payloads):
                freeze(relative, content)
            samples.append(sample)
            calibration.append(evaluation["calibration"])
            failure_count += int(not validation["ok"])
    pack = {
        "schema": PACK_SCHEMA_V2, **VERSIONS, **PREVIEW, "safety": SAFETY_DECLARATION,
        "execution_id": task.execution_id, "horizon": horizon,
        "rule_candidate_path": _RULE, "samples": samples, "hashes": hashes,
        "failure_count": failure_count, "review_status": "pending_review" if failure_count else "challenger",
        "calibration": summarize_calibration(calibration),
    }
    if signer is not None:
        pack["signing"] = signer.metadata
    return pack


def recompute_pack(root: Path, pack: dict, signature: dict) -> dict:
    from smartmoney_cub_harness.evidence_pack import _json_object

    report: dict = {
        "schema": REPLAY_SCHEMA_V2, **VERSIONS, **PREVIEW, "safety": SAFETY_DECLARATION,
        "evidence_status": "blocked", "hash_mismatches": [], "result_mismatches": [],
        "failure_count": 0, "samples": [], "horizon": pack["horizon"],
    }
    contents = {}
    for path, digest in pack["hashes"].items():
        try:
            data = scoped_artifact(root, path).read_bytes()
            if hashlib.sha256(data).hexdigest() == digest:
                contents[path] = data
                continue
        except (OSError, ValueError):
            pass
        report["hash_mismatches"].append(path)
    if report["hash_mismatches"]:
        report["reason"] = "hash_mismatch"
        return report

    calibrations = []
    for sample in pack["samples"]:
        paths = _inventory(sample)
        try:
            manifest, decision, outcome, stored, market = [_json_object(contents[path]) for path in paths[:5]]
            benchmark = _json_object(contents[paths[5]]) if sample["has_benchmark"] else None
            if (
                market.get("cost_model_version") != pack["cost_model_version"]
                or market.get("calendar_version") != pack["calendar_version"]
                or outcome.get("schema") != OUTCOME_SCHEMA or stored.get("schema") != EVALUATOR_SCHEMA
                or not _versions_match(outcome) or not _versions_match(stored)
                or outcome.get("horizon") != pack["horizon"] or stored.get("horizon") != pack["horizon"]
            ):
                report["reason"] = SCHEMA_CONFLICT
                report["result_mismatches"].append(SCHEMA_CONFLICT)
                return report
            artifacts = (manifest, decision, outcome, stored, market)
            if benchmark is not None:
                artifacts += (benchmark,)
            if any(artifact.get("safety") != SAFETY_DECLARATION for artifact in artifacts):
                raise ValueError("invalid_artifact_safety")
            actual = evaluate_decision_v2(
                decision, outcome, manifest, signature_status="signed_unverified" if "signing" in pack else "unsigned",
            )
            if canonical_bytes(actual) != canonical_bytes(stored):
                raise ValueError("evaluation_mismatch")
            if not actual["process_quality"]["checks"]["zero_future_leakage"]:
                raise ValueError("invalid_decision_availability")
            trust = actual["execution_trust"]
            report["failure_count"] += int(not trust["manifest_validation"]["ok"])
            trust.update(signature)
            report["samples"].append({"sample_id": sample["sample_id"], "evaluation": actual})
            calibrations.append(actual["calibration"])
        except (ValueError, TypeError, KeyError, OverflowError):
            report["result_mismatches"].append(sample["sample_id"])
    report["calibration"] = summarize_calibration(calibrations)
    if canonical_bytes(report["calibration"]) != canonical_bytes(pack.get("calibration")):
        report["result_mismatches"].append("calibration")
    if type(pack.get("failure_count")) is not int or pack["failure_count"] != report["failure_count"]:
        report["result_mismatches"].append("failure_count")
    if report["failure_count"] or report["result_mismatches"]:
        report["reason"] = "sample_validation_failed"
    else:
        report["evidence_status"] = "verified"
    return report
