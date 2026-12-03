from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from smartmoney_cub_harness import stats
from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.evidence_pack import build_evidence_pack
from smartmoney_cub_harness.evidence_signing import canonical_bytes, generate_keypair
from smartmoney_cub_harness.evaluator_v2 import evaluate_decision_v2, summarize_calibration
from smartmoney_cub_harness.outcome_v2 import VERSIONS, compute_outcome_v2, validate_pit_row
from smartmoney_cub_harness.promotion_authority import (
    WRITE_DISABLED,
    initialize_promotion_authority,
    request_promotion,
    validate_promotion_metrics,
)
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION as SAFETY

T0 = "2026-06-01T15:30:00+08:00"
D1, D2, D3 = ("2026-06-02", "2026-06-03", "2026-06-04")
CONFLICT = "unsupported_or_conflicting_pack_schema"


def session(day):
    return {"session_id": day, "open_at": f"{day}T09:30:00+08:00", "close_at": f"{day}T15:00:00+08:00"}


def bar(day, prices, **fields):
    times = session(day)
    return {
        "instrument_id": "TOY.SH", "market": "CN-A", "timezone": "Asia/Shanghai", "session_id": day,
        "bar_start_at": times["open_at"], "bar_end_at": times["close_at"],
        "available_at": times["close_at"], "fetched_at": times["close_at"],
        "availability_basis": "explicit_pit_fixture", "data_revision": "toy-r1",
        "adjustment_basis": "unadjusted", "source": "toy_fixture", "quality": "ok",
        **dict(zip(("open", "high", "low", "close"), prices)), **fields,
    }


def toy():
    history_days = [
        str(day) for i in range(31) if (day := date(2026, 6, 1) - timedelta(days=30-i)).weekday() < 5
    ]
    decision = {
        "instrument_id": "TOY.SH", "invalidation_price": 9.5, "confidence_prob": 0.7,
        "safety": SAFETY, "time_stop": "d3_close", "give_up_conditions": ["pattern_failed"], "thesis": "Toy review",
        "data_source": "toy_fixture", "available_at": "2026-06-01T15:00:00+08:00",
        "data_quality_flag": "ok", "action_label": "WATCH",
    }
    manifest = {
        "schema": "smartmoney_cub_run_manifest.v1", "safety": SAFETY, "run_id": "toy",
        "decision_time": T0, "mode": "offline",
        "isolation_verification": {"status": "toy_diagnostic"},
        "data_sources": [{
            "name": "toy_fixture", "fetch_time": "2026-06-01T15:00:00+08:00",
            "available_at": "2026-06-01T15:00:00+08:00", "data_quality_flag": "ok",
        }],
    }
    market = {
        "safety": SAFETY, "instrument_id": "TOY.SH", "currency": "CNY", "market": "CN-A",
        "adjustment_basis": "unadjusted", "timezone": "Asia/Shanghai",
        "observation_asof": "2026-06-04T17:00:00+08:00",
        "calendar_version": VERSIONS["calendar_version"], "cost_model_version": VERSIONS["cost_model_version"],
        "sessions": [session(day) for day in [*history_days, D1, D2, D3]],
        "history": [bar(day, (10, 10.2, 9.8, 10)) for day in history_days],
        "bars": [bar(D1, (10.1, 10.5, 9.9, 10.4)), bar(D2, (10.4, 11.2, 10.3, 11.05))],
        "cost_model": {"buy_bps": 10, "sell_bps": 15},
    }
    return decision, manifest, market


def benchmark():
    def mark(day, boundary, price):
        stamp = session(day)[boundary]
        return bar(
            day, (), instrument_id="TOY-BENCH", price=price,
            bar_start_at=(datetime.fromisoformat(stamp) - timedelta(minutes=1)).isoformat(),
            bar_end_at=stamp, available_at=stamp, fetched_at=stamp,
        )
    return {
        "safety": SAFETY, "currency": "CNY", "adjustment_basis": "unadjusted",
        "instrument_id": "TOY-BENCH", "entry": mark(D1, "open_at", 100), "exit": mark(D2, "close_at", 101),
    }


def outcome(decision, market, benchmark_slice=None, *, horizon="d3", asof=T0):
    return compute_outcome_v2(decision, market, horizon=horizon, decision_asof=asof, benchmark_slice=benchmark_slice)


def test_case_one_normal_open_and_d2_take_profit():
    decision, manifest, market = toy()
    result = outcome(decision, market, benchmark())
    assert result["decision_reference_price"] == 10
    assert result["atr_pct_t0"] == 4
    assert result["initial_risk_pct"] == 5
    assert result["entry_reference_price"] == 10.1
    assert result["first_sellable_at"] == session(D2)["open_at"]
    assert result["triple_barrier"]["hit"] == "upper_tp"
    assert result["exit_price"] == 11
    assert result["gross_return_pct"] == 8.9109
    assert result["net_return_pct"] == 8.6389
    assert result["net_excess_return_pct"] == 7.6389
    assert result["risk_scaled_excess"] == 1.1026
    assert result["r_multiple"] == 1.7278
    assert result["cost_basis"] == "simulated_estimate"
    evaluation = evaluate_decision_v2(decision, result, manifest)
    assert evaluation["calibration"]["y"] == 1
    assert evaluation["calibration"]["brier_score"] == 0.09
    assert evaluation["process_quality"]["score"] == 100
    assert evaluation["outcome_quality"]["net_excess_return_pct"] == 7.6389
    assert evaluation["execution_trust"]["isolation_verification"] == manifest["isolation_verification"]
    assert evaluate_decision_v2({**decision, "confidence_prob": float("nan")}, result, manifest)[
        "calibration"
    ]["status"] == "not_forecast"
    with pytest.raises(ValueError, match="invalid_outcome_metric"):
        evaluate_decision_v2(decision, {**result, "net_return_pct": float("nan")}, manifest)


def test_case_two_d1_stop_latches_until_d2_open():
    decision, manifest, market = toy()
    market["bars"] = [bar(D1, (10, 10.1, 9.4, 9.45)), bar(D2, (9.3, 9.5, 9.2, 9.4))]
    result = outcome(decision, market)
    assert result["triple_barrier"]["hit"] == "lower_sl"
    assert result["triple_barrier"]["hit_at"] == session(D1)["close_at"]
    assert result["barrier_latched"] is True
    assert result["earliest_fill_at"] == result["exit_time"] == session(D2)["open_at"]
    assert result["gross_return_pct"] == -7
    assert evaluate_decision_v2(decision, result, manifest)["calibration"]["y"] == 0


def test_case_three_open_already_below_invalidation():
    decision, manifest, market = toy()
    market["bars"][0] = bar(D1, (9.4, 10.1, 9.3, 9.8))
    result = outcome(decision, market)
    assert result["execution_status"] == "gapped_past_invalidation"
    assert result["tradable"] is False
    assert result["triple_barrier"]["hit"] == "unfillable"
    assert result["r_multiple"] is None
    calibration = evaluate_decision_v2(decision, result, manifest)["calibration"]
    assert calibration["status"] == "unresolved_label"
    assert calibration["effective_sample_count"] == calibration["coverage"] == 0
    assert calibration["brier_score"] is calibration["log_loss"] is None


@pytest.mark.parametrize("basis", ["exchange_close_confirmed", "verified_feed_timestamp", "explicit_pit_fixture"])
def test_pit_whitelist(basis):
    row = bar("2026-06-01", (10, 10.2, 9.8, 10), availability_basis=basis)
    assert validate_pit_row(row, T0)["fidelity"] == "strict_pit"


@pytest.mark.parametrize(
    "mutation, reason",
    [
        ({"quality": None}, "missing_pit_fields"),
        ({"source": ""}, "missing_pit_fields"),
        ({"availability_basis": "guessed"}, "unverified"),
        ({"bar_start_at": "2026-06-01T09:30:00"}, "timezone-aware"),
        ({"available_at": "2026-06-01T14:59:00+08:00"}, "time_order"),
        ({"open": float("nan")}, "invalid_number"),
    ],
)
def test_pit_rejects_invalid_rows(mutation, reason):
    decision, _, market = toy()
    market["history"][-1].update(mutation)
    with pytest.raises(ValueError, match=reason):
        outcome(decision, market)


def test_no_same_bar_features_or_future_availability_and_legacy_cache():
    decision, _, market = toy()
    market["bars"][0]["high"] = 10_000
    assert outcome(decision, market)["atr_pct_t0"] == 4
    with pytest.raises(ValueError, match="future_leakage"):
        outcome(decision, market, asof="2026-06-01T14:59:00+08:00")
    market["history"][-1].pop("available_at")
    result = outcome(decision, market)
    assert result["fidelity"] == "estimated_cache"
    assert result["promotion_eligible"] is False
    assert result["atr_pct_t0"] == 4


def test_first_session_after_weekend_is_not_shifted_on_suspension_or_absence():
    decision, _, market = toy()
    friday = "2026-05-29T15:30:00+08:00"
    monday = "2026-06-01"
    monday_bar = market["history"].pop()
    market["bars"].insert(0, monday_bar)
    assert outcome(decision, market, asof=friday)["entry_reference"] == session(monday)["open_at"]
    monday_bar["session_status"] = "suspended"
    result = outcome(decision, market, asof=friday)
    assert result["execution_status"] == "suspended"
    assert result["sessions"][0]["session_id"] == monday
    market["bars"].pop(0)
    assert outcome(decision, market, asof=friday)["execution_status"] == "data_missing"


def test_vwap_requires_exact_window_units():
    decision, _, market = toy()
    market["precision"] = "vwap_ref"
    market["bars"][0].update(turnover=10200, volume=1000, turnover_currency="CNY")
    assert outcome(decision, market)["execution_status"] == "unavailable"
    market["bars"][0]["volume_unit"] = "shares"
    result = outcome(decision, market)
    assert result["entry_reference_price"] == 10.2
    assert result["entry_reference"] == session(D1)["close_at"]


def test_locked_down_limit_delays_latched_exit_or_right_censors():
    decision, manifest, market = toy()
    market["bars"] = [
        bar(D1, (10, 10.5, 9.4, 9.45)), bar(D2, (8.5, 8.5, 8.5, 8.5), limit_down_locked=True),
        bar(D3, (8.3, 8.5, 8.2, 8.4)),
    ]
    result = outcome(decision, market)
    assert result["exit_time"] == session(D3)["open_at"]
    assert result["exit_price"] == 8.3
    market["bars"][-1]["limit_down_locked"] = True
    result = outcome(decision, market)
    assert result["exit_status"] == "right_censored"
    assert result["triple_barrier"]["hit"] == "lower_sl"
    assert result["label_available_at"] is None
    assert evaluate_decision_v2(decision, result, manifest)["calibration"]["status"] == "unresolved_label"
    market["bars"].pop()
    market["observation_asof"] = session(D2)["close_at"]
    assert outcome(decision, market)["exit_status"] == "right_censored"
    market["observation_asof"] = session(D3)["close_at"]
    result = outcome(decision, market)
    assert result["exit_status"] == "data_missing"
    assert evaluate_decision_v2(decision, result, manifest)["calibration"]["y"] is None


@pytest.mark.parametrize("op, hit, exit_price", [(10.4, "lower_sl", 9.5), (11.1, "upper_tp", 11.1), (9.2, "lower_sl", 9.2)])
def test_same_bar_open_first_then_pessimistic_order(op, hit, exit_price):
    decision, _, market = toy()
    market["bars"][1] = bar(D2, (op, 11.5, 9.1, 10))
    result = outcome(decision, market)
    assert result["triple_barrier"]["hit"] == hit
    assert result["exit_price"] == exit_price


def test_d1_vertical_cannot_sell_t_plus_one_and_t_plus_zero_neutral():
    decision, manifest, market = toy()
    market["bars"][0] = bar(D1, (10, 10.1, 9.9, 10))
    market["cost_model"] = {"buy_bps": 0, "sell_bps": 0}
    assert outcome(decision, market, horizon="d1")["exit_status"] == "right_censored"
    market["market"] = "TOY-T0"
    for row in market["history"] + market["bars"]:
        row["market"] = market["market"]
    result = outcome(decision, market, horizon="d1")
    assert result["exit_time"] == session(D1)["close_at"]
    evaluation = evaluate_decision_v2(decision, result, manifest)
    assert evaluation["outcome_quality"]["status"] == "neutral"
    assert evaluation["quadrant"] is None
    assert evaluation["calibration"]["y"] == 0


def test_actual_net_fills_do_not_backfill_inputs_or_reapply_fees():
    decision, manifest, market = toy()
    matched = {
        "instrument_id": "TOY.SH", "currency": "CNY", "adjustment_basis": "unadjusted", "quantity": 1,
    }
    market["actual_fills"] = {
        "entry": {**matched, "filled_at": session(D1)["open_at"], "price": 10.1, "net_cash": 10.2},
        "exit": {
            **matched, "filled_at": session(D2)["close_at"], "price": 11, "net_cash": 10.9,
            "invalidation_price": 1000, "thesis": "post-trade thesis", "tags": ["post-trade-tag"],
        },
    }
    market["cost_model"] = {"buy_bps": 900, "sell_bps": 750}
    result = outcome(decision, market)
    assert result["cost_basis"] == "actual_net_fill"
    assert result["net_return_pct"] == round((10.9 / 10.2 - 1) * 100, 4)
    assert result["initial_risk_pct"] == 5
    assert result["triple_barrier"]["lower_sl"] == 9.5
    del decision["invalidation_price"]
    del decision["thesis"]
    result = outcome(decision, market)
    assert result["execution_status"] == "indeterminate"
    checks = evaluate_decision_v2(decision, result, manifest)["process_quality"]["checks"]
    assert not checks["valid_invalidation"] and not checks["thesis"]


def test_fallback_zero_atr_missing_forecast_and_unsynced_benchmark():
    decision, manifest, market = toy()
    decision.pop("confidence_prob")
    baseline = benchmark()
    baseline["currency"] = "USD"
    result = outcome(decision, market, baseline)
    evaluation = evaluate_decision_v2(decision, result, manifest)
    assert evaluation["calibration"]["status"] == "not_forecast"
    assert evaluation["calibration"]["brier_score"] is evaluation["calibration"]["log_loss"] is None
    assert result["net_excess_return_pct"] is result["risk_scaled_excess"] is None
    decision["enable_atr_fallback"] = True
    decision.pop("invalidation_price")
    result = outcome(decision, market)
    assert result["initial_risk_pct"] == 6
    assert result["triple_barrier"]["lower_sl"] == pytest.approx(9.4)
    for row in market["history"]:
        row.update(high=10, low=10)
    assert outcome(decision, market)["execution_status"] == "indeterminate"
    decision["invalidation_price"] = 9.5
    result = outcome(decision, market, benchmark())
    assert result["atr_pct_t0"] == 0
    assert result["net_excess_return_pct"] == 7.6389
    assert result["risk_scaled_excess"] is None


def _write(path, payload):
    path.write_bytes(json.dumps(payload, indent=2).encode() + b" \n")
    return path


def _run(tmp_path, capsys, *, with_benchmark=True):
    run = tmp_path / "run"
    run.mkdir()
    decision, manifest, market = toy()
    _write(run / "decision.json", decision)
    _write(run / "run_manifest.json", manifest)
    market_path = _write(tmp_path / "input_market.json", market)
    benchmark_path = _write(tmp_path / "input_bench.json", benchmark())
    options = ["--benchmark-source", str(benchmark_path)] if with_benchmark else []
    assert main([
        "build-outcome", str(run), "--horizon", "d3", "--version", "v2", "--price-source", str(market_path), *options,
    ]) == 0
    assert json.loads(capsys.readouterr().out)["safety"] == SAFETY
    assert main(["evaluate-run", str(run), "--horizon", "d3", "--version", "v2"]) == 0
    assert json.loads(capsys.readouterr().out)["outcome_quality"]["net_return_pct"] == 8.6389
    return run, market_path, benchmark_path


@pytest.mark.parametrize("signed", [True, False])
def test_v2_pack_cli_replay_offline_inventory_and_bridge(signed, tmp_path, capsys, monkeypatch):
    run, market_path, benchmark_path = _run(tmp_path, capsys, with_benchmark=signed)
    pack = tmp_path / "pack"
    rule = _write(tmp_path / "rule.json", {"rule_id": "toy"})
    options = trust = []
    if signed:
        private = tmp_path / "toy.key"
        public = tmp_path / "toy.pub"
        generate_keypair(private, public)
        options = ["--signing-key", str(private)]
        trust = ["--trusted-key", str(public), "--require-signature"]
    assert main([
        "build-evidence-pack", str(pack), "--sample", str(run), "--rule-candidate", str(rule),
        "--horizon", "d3", "--pack-version", "v2", *options,
    ]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["promotion_eligible"] is False
    for original, name in [(market_path, "market_slice.json"), (benchmark_path, "benchmark_slice.json")][:2 if signed else 1]:
        path = f"samples/toy/{name}"
        assert saved["hashes"][path] == hashlib.sha256(original.read_bytes()).hexdigest()
        assert (pack / path).read_bytes() == original.read_bytes()
    market_path.unlink()
    benchmark_path.unlink()
    import socket

    def forbid_network(*args, **kwargs):
        raise AssertionError("offline replay attempted network access")

    monkeypatch.setattr(socket, "create_connection", forbid_network)
    assert main(["replay-evidence-pack", str(pack), *trust]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["signature_status"] == ("verified" if signed else "unsigned")
    assert report["promotion_eligibility_reason"] == "phase1_scoring_preview_only"
    assert report["calibration"]["brier_score"] == 0.09
    assert main(["export-mycevo-candidate", str(pack), "--output-dir", str(tmp_path / "export"), *trust]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "mycevo_v2_not_enabled_in_phase1"
    path = f"samples/toy/{'benchmark_slice.json' if signed else 'market_slice.json'}"
    with (pack / path).open("ab") as file:
        file.write(b" ")
    assert main(["replay-evidence-pack", str(pack), *trust]) == 2
    assert json.loads(capsys.readouterr().out)["hash_mismatches"] == [path]


@pytest.mark.parametrize("mutation", ["unknown", "manifest_version", "sample_version", "outcome_version", "evaluation"])
def test_v2_schema_conflicts_and_deterministic_evaluation(tmp_path, capsys, mutation):
    run, _, _ = _run(tmp_path, capsys)
    pack = tmp_path / "pack"
    manifest = build_evidence_pack(pack, [run], {"rule_id": "toy"}, horizon="d3", pack_version="v2")
    if mutation == "unknown":
        manifest["schema"] = "unknown"
    elif mutation == "manifest_version":
        manifest.pop("calendar_version")
    elif mutation == "sample_version":
        manifest["samples"][0]["cost_model_version"] = "other"
    else:
        name = "outcome_v2.json" if mutation == "outcome_version" else "evaluation_v2.json"
        relative = f"samples/toy/{name}"
        path = pack / relative
        payload = json.loads(path.read_bytes())
        if mutation == "outcome_version":
            payload["policy_version"] = "other"
        else:
            payload["calibration"]["brier_score"] = 0
        path.write_bytes(canonical_bytes(payload))
        manifest["hashes"][relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    content = canonical_bytes(manifest)
    (pack / "evidence_pack.json").write_bytes(content)
    (pack / "evidence_pack.sha256").write_text(hashlib.sha256(content).hexdigest() + "\n")
    assert main(["replay-evidence-pack", str(pack)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["evidence_status"] == "blocked"
    assert report["reason"] == ("sample_validation_failed" if mutation == "evaluation" else CONFLICT)


def test_manifest_future_leakage_is_rejected_in_v2_cli(tmp_path, capsys):
    run, market, _ = _run(tmp_path, capsys)
    manifest_path = run / "run_manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["data_sources"][0]["available_at"] = session(D1)["open_at"]
    _write(manifest_path, manifest)
    assert main([
        "build-outcome", str(run), "--horizon", "d3", "--version", "v2", "--price-source", str(market),
    ]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "future_leakage:manifest"


def test_calibration_ece_starts_at_fifty_valid_pairs():
    pair = {"status": "scored", "y": 1, "confidence_prob": 0.7}
    assert "ece" not in summarize_calibration([pair] * 49 + [{"status": "not_forecast"}])
    assert summarize_calibration([pair] * 50)["ece"] == 0.3


@pytest.mark.parametrize("function", [stats.brier_score, stats.log_loss])
@pytest.mark.parametrize("p, y", [([], []), ([1.0, 0.5], [0]), ([float("nan")], [0]), ([1.0], [float("inf")]), ([1.01], [0])])
def test_shared_statistics_reject_invalid_pairs(function, p, y):
    with pytest.raises(ValueError):
        function(p, y)


def test_shared_statistics_values_and_purge_until_latest_maturity():
    assert stats.normal_cdf(0) == 0.5
    assert stats.brier_score([0.7], [1]) == pytest.approx(0.09)
    assert stats.log_loss([0], [1]) == -math.log(1e-6)
    assert stats.wilson_ci(5, 10) == pytest.approx((0.236593, 0.763407), abs=1e-6)
    assert stats.mcnemar_test([True] * 4, [False] * 4)["p_value"] == 0.125
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    times = [t0 + timedelta(days=i) for i in range(9)]
    windows = [
        {"decision_asof": t, "label_available_at": t} for t in times
    ]
    windows[0].update(mae_mfe_end_at=times[3])
    windows[1].update(post_window_end_at=times[3])
    windows[2].update(first_sellable_at=times[4])
    windows[3].update(label_available_at=times[6])
    split = list(stats.purged_embargoed_splits(windows, n_splits=3, embargo=timedelta(days=1)))
    assert split[0] == ([6, 7, 8], [0, 1, 2])
    assert split[1] == ([8], [3, 4, 5])
    assert split[2] == ([0, 1, 2, 4, 5], [6, 7, 8])


def test_phase_one_authority_stays_empty_and_rejects_incomplete_metrics(tmp_path):
    metrics = {
        "sample_count": 20, "future_leakage_count": 0, "failure_count": 0,
        "false_alert_rate": 0.1, "missed_opportunity_rate": 0.2, "risk_contract_violation_rate": 0,
        "false_alert_denominator": 10, "missed_opportunity_denominator": 10, "risk_contract_denominator": 20,
    }
    validate_promotion_metrics(metrics)
    for field, bad in (
        ("sample_count", 0), ("false_alert_denominator", 0), ("failure_count", float("inf")),
        ("false_alert_rate", float("nan")), ("missed_opportunity_rate", "unavailable"),
    ):
        with pytest.raises(ValueError):
            validate_promotion_metrics({**metrics, field: bad})
    with pytest.raises(ValueError, match="missing"):
        validate_promotion_metrics({key: value for key, value in metrics.items() if key != "sample_count"})
    path = initialize_promotion_authority(tmp_path)
    assert path == tmp_path / "state" / "promotion_authority.sqlite3"
    assert request_promotion(tmp_path)["reason"] == WRITE_DISABLED
    with sqlite3.connect(path) as connection:
        assert {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} == {
            "candidates", "evaluations", "approvals", "champions", "promotion_events", "outbox",
        }
        with pytest.raises(sqlite3.IntegrityError, match=WRITE_DISABLED):
            connection.execute("INSERT INTO champions VALUES ('toy', 'toy-hash', 1)")
        assert connection.execute("SELECT COUNT(*) FROM champions").fetchone()[0] == 0
        connection.execute("INSERT INTO candidates VALUES ('toy-hash', '{}')")
        with pytest.raises(sqlite3.IntegrityError, match="immutable_promotion_record"):
            connection.execute("INSERT OR REPLACE INTO candidates VALUES ('toy-hash', 'new')")
        with pytest.raises(sqlite3.IntegrityError, match="immutable_promotion_record"):
            connection.execute("DELETE FROM candidates WHERE candidate_hash = 'toy-hash'")
