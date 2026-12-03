from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.decision_quality import analyze_decision_quality
from smartmoney_cub_harness.episodes import rebuild_position_episodes
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION


T0 = datetime(2025, 1, 2, 9, 30, tzinfo=timezone.utc)


def fill(fill_id, side, minute, price, quantity, **extra):
    at = T0 + timedelta(minutes=minute)
    return {"fill_id": fill_id, "symbol": "TOY", "side": side, "trade_date": str(at.date()),
            "trade_time": at.timetz().isoformat(), "price": price, "quantity": quantity,
            "commission": "0.10", "currency": "USD", "account_id": "toy", "market": "TOY",
            **extra}


def mark(start, end, **extra):
    left, right = (T0 + timedelta(minutes=offset) for offset in (start, end))
    return {
        "instrument_id": "TOY", "market": "TOY", "timezone": "UTC", "session_id": str(right.date()),
        "bar_start_at": left.isoformat(), "bar_end_at": right.isoformat(), "available_at": right.isoformat(),
        "availability_basis": "explicit_pit_fixture", "fetched_at": right.isoformat(), "data_revision": "toy1",
        "adjustment_basis": "unadjusted", "source": "toy", "quality": "confirmed", "currency": "USD",
        **extra,
    }


def test_fifo_full_lifecycle_and_context_isolation():
    rows = [
        fill("1", "BUY", 0, "10.10", "1.2", thesis="initial", tags=["toy"]),
        fill("2", "SELL", 1, "9.10", ".4", thesis="outcome", invalidation_price=99, tags=["poison"]),
        fill("3", "BUY", 2, "11.10", ".8", thesis="later", regime="later"),
        fill("4", "SELL", 3, "12.10", "1.6", thesis="outcome"),
        fill("5", "BUY", 4, "10.10", "2"),
        fill("6", "SELL", 5, "9.10", "1"),
    ]
    closed, opened = rebuild_position_episodes(rows)
    assert closed.status == "closed" and closed.remaining_quantity == 0
    assert (closed.scaling_in_count, closed.scaling_out_count) == (1, 1)
    assert closed.gross_pnl == Decimal("2.00")
    assert closed.net_pnl == Decimal("1.60")
    assert closed.total_fees == Decimal("0.40")
    assert closed.holding_seconds == 180
    assert closed.entry_context.thesis == "initial"
    assert closed.entry_context.tags == ("toy",)
    assert closed.entry_context.invalidation_price is None
    assert closed.entry_context.regime == ""
    assert closed.to_dict()["safety"] == SAFETY_DECLARATION
    with pytest.raises(FrozenInstanceError):
        closed.status = "open_right_censored"
    assert opened.status == "open_right_censored" and opened.remaining_quantity == 1
    assert opened.net_pnl == Decimal("-1.15")
    assert opened.holding_days is None
    assert [match.quantity for match in closed.matches] == [Decimal(".4"), Decimal(".8"), Decimal(".8")]
    assert rebuild_position_episodes(reversed(rows))[0].episode_id == closed.episode_id


def test_left_truncation_corporate_action_and_short_scope():
    no_entry, long, short = rebuild_position_episodes([
        fill("1", "SELL", 0, 9, 1, thesis="poison"),
        fill("2", "BUY", 1, 10, 1, corporate_action_flag=True),
        fill("3", "SELL_OPEN", 2, 10, 2),
        fill("4", "SELL", 3, 11, 1),
        fill("5", "BUY_CLOSE", 4, 8, 2),
    ], allow_shorts=True)
    assert no_entry.left_truncated and no_entry.net_pnl is None and no_entry.entry_context is None
    assert long.corporate_action_flag is True
    assert short.direction == "SHORT" and short.net_pnl == Decimal("3.8")
    report = analyze_decision_quality([no_entry, long, short])
    assert report["episodes"][no_entry.episode_id]["stock_picking"]["status"] == "incomplete_lifecycle"


def test_graceful_capabilities_and_pure_closed_disposition():
    first, open_episode = rebuild_position_episodes([
        fill("1", "BUY", 0, 10, 1), fill("2", "SELL", 5, 11, 1), fill("3", "BUY", 6, 10, 1),
    ])
    report = analyze_decision_quality([first, open_episode])
    row = report["episodes"][first.episode_id]
    assert row["stock_picking"]["actual_net_pnl"] == .8
    assert row["stock_picking"]["status"] == "insufficient_market_data"
    assert row["entry_timing"]["status"] == "insufficient_market_data"
    assert row["initial_sizing"]["status"] == "insufficient_nav"
    assert row["scaling_in"]["status"] == row["scaling_out"]["status"] == "not_applicable"
    assert row["exit_timing"]["mfe_mode"] == "unknown"
    assert report["capability_matrix"]["stock_picking"] == {
        "eligible_episodes": 1, "mature_samples": 0, "data_missing": 1, "not_applicable": 0, "right_censored": 1,
    }
    risk = report["realized_by_currency"]["USD"]
    assert risk["cvar_95_status"] == "low_support" and risk["cvar_95"] is None
    assert risk["net_expectancy"] == .8
    disposition = report["behavior"]["disposition_effect"]
    assert disposition["mode"] == "closed_descriptive_only"
    assert {"pgr", "plr", "risk_set_survival_ratio"}.isdisjoint(disposition)


def test_full_market_capabilities_with_negative_capture_and_risk_set():
    closed, opened = rebuild_position_episodes([
        fill("1", "BUY", 0, 10, 1), fill("2", "BUY", 0, 10, 1, symbol="OTHER"),
        fill("3", "BUY", 1, 11, 1), fill("4", "SELL", 2, 10, 1),
        fill("5", "SELL", 3, 9, 1),
    ])
    cutoff = T0 + timedelta(days=2)
    evidence = {closed.episode_id: {
        "benchmark": {"currency": "USD", "adjustment_basis": "unadjusted", "instrument_id": "INDEX",
                      "entry": mark(-1, 0, instrument_id="INDEX", price=100),
                      "exit": mark(2, 3, instrument_id="INDEX", price=102)},
        "entry_references": {
            name: {"method": "session_open", "session_open_at": T0.isoformat(),
                   "session_close_at": (T0 + timedelta(hours=6)).isoformat(),
                   "session_id": str(T0.date()), "mark": mark(-1, 0, price=10)}
            for name in ("1", "3")
        },
        "nav": {"account_id": "toy", "currency": "USD", "nav": 100, "complete_holdings": True,
                "holdings_volatility_pct": {"OTHER": 4}, "entry_volatility_pct": 2,
                "at": (T0 - timedelta(minutes=2)).isoformat(),
                "available_at": (T0 - timedelta(minutes=1)).isoformat()},
        "holding_path": [mark(index, index + 1, open=10, low=9, close=10, high=13) for index in range(3)],
        "adjustment_events": [{"kind": "non_execution_fee", "fee": .25,
                               "at": (T0 + timedelta(minutes=2)).isoformat(),
                               "available_at": (T0 + timedelta(minutes=2)).isoformat()}],
        "post_exit_mark": mark(1442, 1443, price=10),
    }}
    at = (T0 + timedelta(minutes=3)).isoformat()
    observed = [
        {"episode_id": closed.episode_id, "at": at, "available_at": at, "marked_net_pnl": -2.4, "realized": True},
        {"episode_id": opened.episode_id, "at": at, "available_at": at, "marked_net_pnl": .5, "realized": False},
    ]
    data = analyze_decision_quality([closed, opened], evidence=evidence, observation_asof=cutoff, risk_set=observed)
    row = data["episodes"][closed.episode_id]
    assert all(capability["status"] == "ok" for capability in row.values())
    assert row["stock_picking"]["net_excess_return_pct"] == pytest.approx(-2.4 / 21.2 * 100 - 2)
    assert row["entry_timing"]["bps"] == pytest.approx(500)
    assert row["initial_sizing"]["weight_pct"] == 10
    assert row["initial_sizing"]["equal_risk_weight_pct"] == pytest.approx(200 / 3)
    assert row["scaling_in"]["lots"][0]["incremental_net_pnl"] == -2.2
    assert row["scaling_out"]["price_contribution"] == 1
    events = row["size_adjusting"]["exposure_events"]
    assert len(events) == 3
    assert next(event for event in events if event["overlaps"] is None)["fee_basis"] == "audit_only"
    assert row["exit_timing"]["mfe_net_pnl"] == pytest.approx(4.8)
    assert row["exit_timing"]["capture_ratio"] == pytest.approx(-.5)
    assert data["behavior"]["profit_giveback"]["rate"] == 1
    effect = data["behavior"]["disposition_effect"]
    assert effect["pgr"] == 0 and effect["plr"] == 1
    with pytest.raises(ValueError, match="omits observed open exposures"):
        analyze_decision_quality([closed, opened], observation_asof=cutoff, risk_set=observed[:1])
    with pytest.raises(ValueError, match="future_leakage"):
        analyze_decision_quality([closed, opened], evidence=evidence, observation_asof=T0 + timedelta(minutes=3))


def test_mfe_nonpositive_and_short_profit_giveback():
    long, short = rebuild_position_episodes([
        fill("1", "BUY", 0, 10, 1), fill("2", "SELL", 1, 9, 1),
        fill("3", "SELL_OPEN", 2, 10, 1), fill("4", "BUY_CLOSE", 3, 11, 1),
    ], allow_shorts=True)
    report = analyze_decision_quality([long, short], observation_asof=T0 + timedelta(minutes=3), evidence={
        long.episode_id: {"holding_path": [mark(0, 1, open=10, close=9, low=9, high=10)]},
        short.episode_id: {"holding_path": [mark(2, 3, open=10, close=11, low=9, high=11)]},
    })
    assert report["episodes"][long.episode_id]["exit_timing"]["capture_ratio"] is None
    assert report["episodes"][short.episode_id]["exit_timing"]["mfe_net_pnl"] == .9
    assert report["behavior"]["profit_giveback"]["rate"] == 1


def test_partial_holding_path_gives_a_lower_bound_and_no_capture():
    episode, = rebuild_position_episodes([fill("1", "BUY", 0, 10, 1), fill("2", "SELL", 3, 9, 1)])
    evidence = {episode.episode_id: {"holding_path": [mark(1, 2, open=10, close=10, high=12, low=9)]}}
    report = analyze_decision_quality([episode], evidence=evidence, observation_asof=T0 + timedelta(minutes=3))
    timing = report["episodes"][episode.episode_id]["exit_timing"]
    assert timing["mfe_mode"] == "lower_bound"
    assert timing["mfe_lower_bound"] == 1.9
    assert timing["capture_ratio"] is None
    assert report["behavior"]["profit_giveback"]["data_missing"] == 1


def test_cvar_after_fifty_mature_samples():
    rows = [record for index in range(50) for record in (
        fill(f"b{index}", "BUY", 2 * index, 100, 1),
        fill(f"s{index}", "SELL", 2 * index + 1, 100 - index, 1),
    )]
    risk = analyze_decision_quality(rebuild_position_episodes(rows))["realized_by_currency"]["USD"]
    assert risk["mature_samples"] == 50 and risk["fee_coverage"] == 1
    assert risk["cvar_95_status"] == "ok"
    assert risk["cvar_95"] == pytest.approx((-49.2 - 48.2 - .5 * 47.2) / 2.5)


def test_next_entry_strictly_after_loss_and_nonoverlapping_bursts():
    episodes = rebuild_position_episodes([
        fill("1", "BUY", 0, 10, 1), fill("2", "SELL", 1, 11, 1),
        fill("3", "BUY", 5, 10, 2), fill("4", "SELL", 7, 9, 2),
        fill("5", "BUY", 6, 10, 15, symbol="BEFORE"),
        fill("6", "BUY", 7, 10, 15, symbol="TIED"),
        fill("7", "BUY", 10, 10, 3, symbol="AFTER"),
    ])
    report = analyze_decision_quality(episodes, burst_window=timedelta(minutes=5))
    behavior = report["behavior"]
    assert behavior["post_loss_sizing_tilt"]["median"] == 2
    assert [row["entries"] for row in behavior["overtrading_burst"]["by_account"]["toy"]["windows"]] == [1, 3, 1]


@pytest.mark.parametrize("command", ["analyze-episodes", "analyze-style"])
def test_read_only_cli(command, tmp_path, capsys):
    input_path = tmp_path / "toy.json"
    input_text = json.dumps({"fills": [fill("1", "BUY", 0, 10, 1), fill("2", "SELL", 1, 11, 1)]})
    input_path.write_text(input_text)
    assert main([command, str(input_path)]) == 0
    assert json.loads(capsys.readouterr().out)["safety"] == SAFETY_DECLARATION
    assert input_path.read_text() == input_text
    assert list(tmp_path.iterdir()) == [input_path]
