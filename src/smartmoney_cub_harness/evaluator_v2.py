"""Four independent dimensions of scientific evaluation."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from smartmoney_cub_harness.evidence_signing import canonical_bytes
from smartmoney_cub_harness.local_files import atomic_write_bytes
from smartmoney_cub_harness.manifest import validate_run_manifest
from smartmoney_cub_harness.outcome_v2 import (
    EVALUATOR_SCHEMA,
    OUTCOME_SCHEMA,
    PREVIEW_ONLY,
    VERSIONS,
    _time,
    finite_number,
)
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.stats import LOG_LOSS_EPS, brier_score, log_loss

EVENT_ID = "upper_tp_before_lower_sl_within_horizon.v1"
BASELINE_PROBABILITY = 0.5
LABELS = {"upper_tp": 1, "lower_sl": 0, "vertical_time": 0}
RETURN_METRICS = (
    "gross_return_pct", "net_return_pct", "benchmark_return_pct", "net_excess_return_pct",
    "risk_scaled_excess", "r_multiple",
)


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _process(decision: dict, outcome: dict, manifest: dict, validation: dict) -> dict:
    reference = outcome.get("decision_reference_price")
    invalidation = decision.get("invalidation_price")
    give_up = decision.get("give_up_conditions")
    asof = _time(manifest.get("decision_time"))
    if _time(outcome.get("decision_asof")) != asof:
        raise ValueError("decision_timestamp_mismatch")
    available_at = decision.get("available_at")
    decision_available = available_at is None or _time(available_at) <= asof
    checks = {
        "safety": decision.get("safety") == SAFETY_DECLARATION,
        "zero_future_leakage": decision_available and not any(
            error.startswith(("future_leakage:", "invalid_available_at:", "timezone_mismatch_decision_time:"))
            for error in validation["errors"]
        ),
        "valid_invalidation": (
            finite_number(reference) and finite_number(invalidation) and 0 < invalidation < reference
        ),
        "time_stop": _nonblank(decision.get("time_stop")),
        "give_up_conditions": isinstance(give_up, list) and bool(give_up) and all(map(_nonblank, give_up)),
        "thesis": _nonblank(decision.get("thesis")),
    }
    score = round(100 * sum(checks.values()) / len(checks), 4)
    return {"score": score, "status": "good" if all(checks.values()) else "bad", "checks": checks}


def _label(outcome: dict) -> int | None:
    if (
        outcome.get("tradable") is not True
        or outcome.get("execution_status") != "entered"
        or outcome.get("exit_status") != "filled"
        or outcome.get("label_available_at") is None
        or not (
            _time(outcome["signal_time"]) < _time(outcome["entry_reference"])
            <= _time(outcome["first_sellable_at"]) <= _time(outcome["exit_time"])
            <= _time(outcome["label_available_at"]) <= _time(outcome["observation_asof"])
        )
    ):
        return None
    return LABELS.get(outcome["triple_barrier"].get("hit"))


def _outcome_quality(outcome: dict, label: int | None) -> dict:
    net = outcome.get("net_return_pct")
    if label is None or not finite_number(net):
        status = "unresolved"
    elif net > 0:
        status = "good"
    elif net < 0:
        status = "bad"
    else:
        status = "neutral"
    return {
        "status": status,
        **{key: outcome.get(key) for key in (
            *RETURN_METRICS, "triple_barrier", "cost_basis", "tradable", "exit_status",
        )},
    }


def summarize_calibration(samples: Sequence[dict]) -> dict:
    pairs = [(sample["confidence_prob"], sample["y"]) for sample in samples if sample["status"] == "scored"]
    probabilities = [p for p, _ in pairs]
    labels = [y for _, y in pairs]
    baseline = [BASELINE_PROBABILITY] * len(pairs)
    result = {
        "event_id": EVENT_ID, "eps": LOG_LOSS_EPS, "total_sample_count": len(samples),
        "effective_sample_count": len(pairs), "coverage": round(len(pairs) / len(samples), 4) if samples else 0.0,
        "brier_score": round(brier_score(probabilities, labels), 4) if pairs else None,
        "log_loss": round(log_loss(probabilities, labels), 4) if pairs else None,
        "baseline_probability": BASELINE_PROBABILITY,
        "baseline_brier_score": round(brier_score(baseline, labels), 4) if pairs else None,
        "baseline_log_loss": round(log_loss(baseline, labels), 4) if pairs else None,
    }
    if len(pairs) >= 50:
        bins: list[list[tuple[float, int]]] = [[] for _ in range(5)]
        for p, y in pairs:
            bins[min(4, int(p * 5))].append((p, y))
        result["ece"] = round(sum(abs(sum(p - y for p, y in bucket)) for bucket in bins) / len(pairs), 4)
    return result


def evaluate_decision_v2(
    decision: dict, outcome: dict, manifest: dict, *, signature_status: str = "unsigned",
) -> dict:
    if (
        outcome.get("schema") != OUTCOME_SCHEMA
        or any(outcome.get(key) != expected for key, expected in VERSIONS.items())
        or outcome.get("safety") != SAFETY_DECLARATION
    ):
        raise ValueError("unsupported_or_conflicting_pack_schema")
    for key in RETURN_METRICS:
        if key not in outcome or (outcome[key] is not None and not finite_number(outcome[key])):
            raise ValueError(f"invalid_outcome_metric:{key}")
    validation = validate_run_manifest(manifest)
    process = _process(decision, outcome, manifest, validation)
    label = _label(outcome)
    quality = _outcome_quality(outcome, label)
    probability = decision.get("confidence_prob")
    forecast = finite_number(probability) and 0 <= probability <= 1
    status = "unresolved_label" if label is None else "scored" if forecast else "not_forecast"
    sample = {
        "status": status, "forecast_status": "forecast" if forecast else "not_forecast",
        "confidence_prob": probability if forecast else None, "y": label,
    }
    quadrant = None
    if (
        outcome.get("fidelity") == "strict_pit"
        and outcome.get("decision_reference_price") is not None
        and process["checks"]["zero_future_leakage"]
        and quality["status"] in ("good", "bad")
    ):
        quadrant = f'{process["status"]}_process_{quality["status"]}_outcome'
    return {
        "schema": EVALUATOR_SCHEMA, **VERSIONS, "safety": SAFETY_DECLARATION, "horizon": outcome["horizon"],
        "process_quality": process, "outcome_quality": quality,
        "calibration": {**sample, **summarize_calibration([sample])},
        "execution_trust": {
            "isolation_verification": manifest.get("isolation_verification"),
            "manifest_validation": validation, "signature_status": signature_status,
        },
        "quadrant": quadrant, "promotion_eligible": False,
        "promotion_eligibility_reason": PREVIEW_ONLY,
    }


def evaluate_run_v2(run_dir: str | Path, horizon: str = "d1") -> dict:
    from smartmoney_cub_harness.evidence_pack import _read_json

    run = Path(run_dir).expanduser()
    outcome = _read_json(run / "outcome_v2.json")
    if outcome.get("horizon") != horizon:
        raise ValueError("outcome_horizon_mismatch")
    evaluation = evaluate_decision_v2(
        _read_json(run / "decision.json"), outcome, _read_json(run / "run_manifest.json"),
    )
    atomic_write_bytes(run / "evaluation_v2.json", canonical_bytes(evaluation))
    return evaluation
