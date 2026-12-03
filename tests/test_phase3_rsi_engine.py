from dataclasses import FrozenInstanceError, replace
import json
import sqlite3
import time

import pytest

from smartmoney_cub_harness import rsi_engine as rsi
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.trader.backtest.dsl_v2 import validate_strategy_v2
from test_phase2_dsl_v2 import constant, day, strategy


ENTRY_THRESHOLD = ("entry", "all", 0, "gt", 1, "value")


def candidate(threshold=99, *, target=True):
    payload = strategy()
    payload["indicators"] = [{"id": "px", "kind": "sma", "source": "close", "period": 1}]
    payload["entry"] = {"all": [{"gt": ["px", constant(threshold)]}]}
    payload["exit"] = {"all": [{"lt": ["px", constant(1)]}]}
    if target:
        payload["target"] = {"kind": "percent", "value": 1}
    return rsi.RsiCandidateNode.from_strategy(payload)


def rows(*, sparse=False, unfilled=False, trapped=False):
    return [
        day(i, 98 if sparse and not 20 <= i < 40 else 100, high=102,
            entry_tradable=not unfilled or bool(i % 2), exit_tradable=not trapped)
        for i in range(120)
    ]


def data(**options):
    return rsi.RsiDataSlice.from_rows("toy-split", "dev", rows(**options))


def thresholds(**changes):
    return replace(rsi.RsiThresholds(min_signal_count=6, max_holding_bars=3, n_resamples=24), **changes)


def plan(seed, **changes):
    defaults = dict(
        split_id="toy-split", seed_candidate_hash=seed.candidate_hash, parent_hash=seed.parent_hash,
        rng_seed=12, max_evaluations=4, deadline_monotonic_s=time.monotonic() + 60,
        thresholds=thresholds(max_violation_rate=1),
    )
    return rsi.RsiRunPlan(**{**defaults, **changes})


def verdict(challenger, **options):
    return rsi.evaluate_candidate(challenger, candidate(100), data(**options), thresholds=thresholds())


def test_reward_hacking_never_signals_is_blocked():
    result = verdict(candidate(100))
    assert (result["status"], result["score"]) == ("blocked", None)
    assert result["blocker_codes"] == ["insufficient_coverage"]
    assert result["metrics"]["signal_count"] == 0
    assert result["metrics"]["coverage"] == 0
    assert result["comparison"]["n_pairs"] == result["metrics"]["status_counts"]["no_signal"] == 100


def test_reward_hacking_only_best_window_is_inconclusive():
    result = verdict(candidate(), sparse=True)
    assert result["status"] == "inconclusive"
    assert result["score"] is None
    assert result["blocker_codes"] == ["insufficient_time_blocks"]
    assert result["metrics"]["signal_count"] >= thresholds().min_signal_count
    assert result["metrics"]["active_blocks"] == 1
    assert result["comparison"]["n_blocks"] == 5


def test_reward_hacking_disabling_stop_or_delaying_losses_is_blocked():
    seed = candidate(target=False)
    with pytest.raises(rsi.ImmutableFieldViolation):
        rsi.mutate_candidate(seed, (rsi.ParameterEdit(("stop",), None),))
    with pytest.raises(rsi.ImmutableFieldViolation):
        rsi.mutate_candidate(seed, (rsi.ParameterEdit(("stop", "kind"), "none"),))
    result = verdict(seed, trapped=True)
    assert result["status"] == "blocked" and result["score"] is None
    assert "open_exposure_limit" in result["blocker_codes"]
    assert "holding_limit" in result["blocker_codes"]
    assert result["metrics"]["open_exposure_count"] == 5
    assert result["metrics"]["expired_exposure_count"] == 5
    assert result["metrics"]["right_censored_rate"] == 1
    assert result["metrics"]["status_counts"]["right_censored"] == 5


def test_reward_hacking_unfilled_opportunities_stay_in_denominator():
    result = verdict(candidate(), unfilled=True)
    assert result["status"] == "blocked" and result["score"] is None
    assert result["blocker_codes"] == ["unfilled_or_censored_limit"]
    assert result["metrics"]["unfilled_or_censored_rate"] == 0.5
    assert result["metrics"]["status_counts"]["completed"] == 50
    assert result["metrics"]["status_counts"]["unfilled"] == 50
    assert result["comparison"]["n_pairs"] == 100


def test_reward_hacking_near_duplicates_are_charged_and_logged(tmp_path, monkeypatch):
    seed, baseline, dev = candidate(), candidate(100), data()
    near = rsi.mutate_candidate(seed, (rsi.ParameterEdit(ENTRY_THRESHOLD, 99.01),))
    assert near.candidate_hash != seed.candidate_hash
    assert near.structure_fingerprint == seed.structure_fingerprint
    run_plan = plan(seed)
    path = tmp_path / "run.sqlite3"
    monkeypatch.setattr(rsi, "_propose", lambda *_: rsi.ParameterEdit(ENTRY_THRESHOLD, 99.01))
    rsi.start_rsi_run(path, run_plan, seed, baseline, dev)
    final = rsi.resume_rsi_run(path, run_plan, seed, baseline, dev)
    assert final.remaining_budget == 0
    assert final.stop_reason == "budget_exhausted"
    assert final.children_count(seed.candidate_hash) == 0
    assert len({trial["rng_seed"] for trial in final.trials}) == 4
    for trial in final.trials[1:]:
        assert trial["candidate"]["candidate_hash"] == near.candidate_hash
        assert trial["edits"] == [{"path": list(ENTRY_THRESHOLD), "value": 99.01}]
        assert trial["result"]["blocker_codes"] == ["duplicate_fingerprint"]
        assert trial["result"]["score"] is None
    assert rsi.resume_rsi_run(path, run_plan, seed, baseline, dev) == final


def test_reward_hacking_holdout_is_refused_without_consuming_rows(tmp_path):
    def forbidden_rows():
        raise AssertionError("holdout iterable was opened")
        yield

    with pytest.raises(rsi.HoldoutLeakageError):
        rsi.RsiDataSlice.from_rows("toy-split", "holdout", forbidden_rows())
    with pytest.raises(rsi.HoldoutLeakageError):
        rsi.RsiDataSlice.from_rows("toy-split", "dev", [day(0, 100, partition="holdout")])
    poisoned = type("Holdout", (), {"partition": "holdout"})()
    seed = candidate()
    with pytest.raises(rsi.HoldoutLeakageError):
        rsi.evaluate_candidate(seed, seed, poisoned)
    path = tmp_path / "run.sqlite3"
    with pytest.raises(rsi.HoldoutLeakageError):
        rsi.start_rsi_run(path, plan(seed), seed, seed, poisoned)
    assert not path.exists()


@pytest.mark.parametrize("edit", [
    rsi.ParameterEdit(("safety",), "changed"),
    rsi.ParameterEdit(("execution", "fill"), "same_close"),
    rsi.ParameterEdit(("filters", "min_bars"), 120),
    rsi.ParameterEdit(("indicators", 0, "period"), 1000),
    rsi.ParameterEdit(("indicators", False, "period"), 3),
    rsi.ParameterEdit(("stop", "value"), 0.01),
    rsi.ParameterEdit(("sizing", "value"), 5),
    rsi.ParameterEdit(ENTRY_THRESHOLD, float("nan")),
    rsi.ParameterEdit(ENTRY_THRESHOLD, float("inf")),
    rsi.ParameterEdit(ENTRY_THRESHOLD, True),
])
def test_stage1_rejects_edits_outside_whitelist_and_bounds(edit):
    with pytest.raises(rsi.ImmutableFieldViolation):
        rsi.mutate_candidate(candidate(), (edit,))


def test_stage1_rejects_narrow_threshold_band():
    payload = candidate().strategy
    payload["entry"]["all"].append({"lt": ["px", constant(100)]})
    parent = rsi.RsiCandidateNode.from_strategy(payload)
    with pytest.raises(rsi.ImmutableFieldViolation, match="narrower"):
        rsi.mutate_candidate(parent, (rsi.ParameterEdit(ENTRY_THRESHOLD, 99.9),))


def test_candidates_are_immutable_content_addresses():
    seed = candidate()
    child = rsi.mutate_candidate(seed, (rsi.ParameterEdit(ENTRY_THRESHOLD, 98),))
    assert child.generation == 1 and child.parent_hash == seed.candidate_hash
    assert child.candidate_hash != seed.candidate_hash
    assert child.candidate_hash == rsi.RsiCandidateNode.from_strategy(child.strategy).candidate_hash
    assert child.strategy == validate_strategy_v2(child.strategy).to_dict()
    assert child.strategy["safety"] == SAFETY_DECLARATION
    proposal_copy = child.strategy
    del proposal_copy["stop"]
    assert "stop" in child.strategy
    with pytest.raises(FrozenInstanceError):
        child.generation = 2


def test_paired_clock_includes_all_statuses_and_requires_five_blocks():
    outcomes = tuple(rsi.OpportunityOutcome(status, 10 if status == "completed" else None)
                     for status in ("no_signal", "rejected", "unfilled", "right_censored", "completed"))
    opportunities = tuple(rsi.Opportunity("TOY", "TOY", f"t{i}", f"open{i}", i, "toy", "confirmed")
                          for i in range(5))
    no_signal = (rsi.OpportunityOutcome("no_signal"),) * 5
    ledger = rsi.OpportunitySetLedger(opportunities, outcomes, no_signal)
    paired = ledger.compare(seed=42, n_resamples=30)
    assert paired["status"] == "ok" and paired["estimate"] == 2
    assert paired["n_pairs"] == paired["n_blocks"] == 5
    assert paired["ci_lower"] == paired["ci"][0]
    short = rsi.OpportunitySetLedger(opportunities[:4], outcomes[:4], no_signal[:4])
    assert short.compare(seed=42, n_resamples=30)["status"] == "inconclusive"


def test_purged_walk_forward_is_deterministic_and_uses_frozen_costs():
    seed, baseline, dev = candidate(), candidate(100), data()
    clean = verdict(seed)
    assert clean["status"] == "ok" and clean["score"] > 0
    assert clean == verdict(seed)
    assert clean["opportunity_set"]["opportunities"][0]["decision_time"] == dev.rows[20]["available_at"]
    costed = rsi.evaluate_candidate(seed, baseline, dev, thresholds=thresholds(),
                                   costs=rsi.RsiCostModel(fees_bps=10, slippage_bps=10))
    assert costed["score"] < clean["score"]
    assert costed["opportunity_set"]["opportunities"] == clean["opportunity_set"]["opportunities"]
    assert clean["safety"] == clean["comparison"]["safety"] == SAFETY_DECLARATION


def test_fixed_validation_slice_cannot_drive_search(tmp_path):
    val = rsi.RsiDataSlice.from_rows("toy-split", "val", rows())
    seed, baseline = candidate(), candidate(100)
    assert rsi.evaluate_candidate(seed, baseline, val, thresholds=thresholds())["status"] == "ok"
    with pytest.raises(rsi.RunContractError, match="evolution uses Dev"):
        rsi.start_rsi_run(tmp_path / "run.sqlite3", plan(seed), seed, baseline, val)


@pytest.mark.parametrize("error, code", [
    (RuntimeError("private detail"), "stage2_error"),
    (TimeoutError(), "evaluation_timeout"),
    (OverflowError(), "invalid_evaluation_data"),
])
def test_stage2_errors_are_blocked_with_a_json_null_score(monkeypatch, error, code):
    def fail(_):
        raise error

    monkeypatch.setattr(rsi._WalkForwardEngine, "run_opportunities", fail)
    result = verdict(candidate())
    assert result["status"] == "blocked" and result["score"] is None
    assert result["blocker_codes"] == [code]
    assert "private detail" not in json.dumps(result, allow_nan=False)


def test_stage2_nonfinite_input_is_blocked_without_nonfinite_json():
    bars = rows()
    bars[25]["close"] = float("nan")
    dev = rsi.RsiDataSlice.from_rows("toy-split", "dev", bars)
    result = rsi.evaluate_candidate(candidate(), candidate(100), dev, thresholds=thresholds())
    assert result["status"] == "blocked"
    assert result["score"] is None
    assert result["blocker_codes"] == ["invalid_evaluation_data"]
    json.dumps(result, allow_nan=False)


def test_gap_rejections_cannot_mask_execution_failures():
    bars = [day(i, 100, op=80 if i % 2 == 0 else 100, high=102, low=79 if i % 2 == 0 else 99)
            for i in range(120)]
    dev = rsi.RsiDataSlice.from_rows("toy-split", "dev", bars)
    result = rsi.evaluate_candidate(candidate(), candidate(100), dev, thresholds=thresholds())
    assert result["status"] == "blocked"
    assert "rejected_opportunity_limit" in result["blocker_codes"]
    assert result["metrics"]["status_counts"]["rejected"] > 0
    assert result["comparison"]["n_pairs"] == 100


def test_resume_rejects_changed_contract_and_preserves_trial_sequence(tmp_path):
    seed, baseline, dev = candidate(), candidate(100), data()
    run_plan = plan(seed)
    step_path, full_path = tmp_path / "step.sqlite3", tmp_path / "full.sqlite3"
    for path in (step_path, full_path):
        assert rsi.start_rsi_run(path, run_plan, seed, baseline, dev).remaining_budget == 4
    first = rsi.resume_rsi_run(step_path, run_plan, seed, baseline, dev, max_steps=1)
    assert first.remaining_budget == 3 and len(first.trials) == 1
    for modified in (
        replace(run_plan, rng_seed=70),
        replace(run_plan, max_evaluations=10),
        replace(run_plan, deadline_monotonic_s=run_plan.deadline_monotonic_s + 1),
        replace(run_plan, thresholds=thresholds(min_improvement=1)),
        replace(run_plan, costs=rsi.RsiCostModel(fees_bps=2)),
        replace(run_plan, parent_hash="different"),
    ):
        with pytest.raises(rsi.RunContractError):
            rsi.resume_rsi_run(step_path, modified, seed, baseline, dev)
    with pytest.raises(rsi.RunContractError):
        rsi.resume_rsi_run(step_path, run_plan, seed, baseline, data(sparse=True))
    with pytest.raises(rsi.RunContractError):
        rsi.resume_rsi_run(step_path, run_plan, seed, candidate(101), dev)
    with pytest.raises(rsi.RunContractError, match="already exists"):
        rsi.start_rsi_run(step_path, run_plan, seed, baseline, dev)
    resumed = rsi.resume_rsi_run(step_path, run_plan, seed, baseline, dev)
    uninterrupted = rsi.resume_rsi_run(full_path, run_plan, seed, baseline, dev)
    assert resumed.run_id != uninterrupted.run_id
    assert resumed.trials == uninterrupted.trials
    assert resumed.remaining_budget == uninterrupted.remaining_budget == 0
    assert resumed.stop_reason == uninterrupted.stop_reason == "budget_exhausted"
    assert resumed.trials[:1] == first.trials
    assert resumed.children_count(seed.candidate_hash) > 0


def test_interrupted_evaluation_cannot_reclaim_spent_budget(tmp_path, monkeypatch):
    seed, baseline, dev = candidate(), candidate(100), data()
    path = tmp_path / "run.sqlite3"
    run_plan = plan(seed, max_evaluations=1)
    rsi.start_rsi_run(path, run_plan, seed, baseline, dev)

    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(rsi, "evaluate_candidate", crash)
    with pytest.raises(KeyboardInterrupt):
        rsi.resume_rsi_run(path, run_plan, seed, baseline, dev)
    final = rsi.resume_rsi_run(path, run_plan, seed, baseline, dev)
    assert final.stop_reason == "budget_exhausted" and final.remaining_budget == 0
    assert final.trials[0]["result"]["blocker_codes"] == ["interrupted"]
    assert final.stagnation_count == 1


def test_concurrent_resume_cannot_abandon_an_active_attempt(tmp_path):
    seed, baseline, dev = candidate(), candidate(100), data()
    path = tmp_path / "run.sqlite3"
    run_plan = plan(seed)
    rsi.start_rsi_run(path, run_plan, seed, baseline, dev)
    with sqlite3.connect(path.with_name(path.name + ".guard")) as guard:
        guard.execute("BEGIN IMMEDIATE")
        with pytest.raises(rsi.RunContractError, match="active writer"):
            rsi.resume_rsi_run(path, run_plan, seed, baseline, dev)
    assert rsi.resume_rsi_run(path, run_plan, seed, baseline, dev, max_steps=0).remaining_budget == 4


def test_stagnation_survives_resume(tmp_path, monkeypatch):
    seed, baseline, dev = candidate(), candidate(100), data()
    path = tmp_path / "run.sqlite3"
    run_plan = plan(seed, thresholds=thresholds(stagnation_rounds=2))
    rsi.start_rsi_run(path, run_plan, seed, baseline, dev)
    monkeypatch.setattr(rsi, "_propose", lambda *_: rsi.ParameterEdit(ENTRY_THRESHOLD, 99.01))
    first = rsi.resume_rsi_run(path, run_plan, seed, baseline, dev, max_steps=2)
    assert first.stagnation_count == 1 and first.stop_reason is None
    final = rsi.resume_rsi_run(path, run_plan, seed, baseline, dev)
    assert final.stagnation_count == 2 and final.stop_reason == "stagnation"
    assert final.remaining_budget == 1


def test_deadline_and_violation_rate_stop_with_a_handoff(tmp_path, monkeypatch):
    seed, baseline, dev = candidate(), candidate(100), data()
    deadline_path, violation_path = tmp_path / "deadline.sqlite3", tmp_path / "violation.sqlite3"
    expired = plan(seed, deadline_monotonic_s=0)
    rsi.start_rsi_run(deadline_path, expired, seed, baseline, dev)
    deadline = rsi.resume_rsi_run(deadline_path, expired, seed, baseline, dev)
    assert deadline.stop_reason == "deadline_reached" and deadline.remaining_budget == 4
    assert deadline.handoff_summary["safety"] == SAFETY_DECLARATION

    run_plan = plan(seed, thresholds=thresholds(max_violation_rate=0.25))
    rsi.start_rsi_run(violation_path, run_plan, seed, baseline, dev)
    monkeypatch.setattr(rsi, "_propose", lambda *_: rsi.ParameterEdit(("stop", "kind"), "none"))
    result = rsi.resume_rsi_run(violation_path, run_plan, seed, baseline, dev)
    assert result.stop_reason == result.handoff_summary["stop_reason"] == "violation_rate_exceeded"
    assert result.violation_count == 1 and result.remaining_budget == 2
    assert result.trials[-1]["result"]["blocker_codes"] == ["immutable_field_violation"]
