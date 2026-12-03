from copy import deepcopy
from datetime import timedelta
import json

import pytest

from smartmoney_cub_harness.cli import main
from smartmoney_cub_harness.episodes import rebuild_position_episodes
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.trader.backtest.dsl import StrategyError
from smartmoney_cub_harness.trader.backtest.dsl_v2 import (
    DSL_SCHEMA, DecisionStump, compile_stump_to_dsl_v2, load_strategy_v2, rule_holds_v2, validate_strategy_v2,
)
from smartmoney_cub_harness.trader.backtest.engine import run_backtest
from smartmoney_cub_harness.trader.style_model import extract_entry_features
from test_phase2_episodes import T0, fill, mark


def constant(value):
    return {"kind": "constant", "value": value}


def strategy():
    return {"schema": DSL_SCHEMA, "version": 2, "name": "toy", "universe": {"symbol": "TOY", "interval": "1d"},
            "indicators": [{"id": "rsi", "kind": "rsi", "source": "close", "period": 2}],
            "entry": {"all": [{"lt": ["rsi", constant(30.0)]}]},
            "exit": {"all": [{"gt": ["rsi", constant(90.0)]}]},
            "stop": {"kind": "percent", "value": 10}, "target": {"kind": "none"},
            "sizing": {"kind": "fixed_quantity", "value": 2}, "filters": {"session": None, "min_bars": 0},
            "execution": {"fill": "next_open"}}


def day(index, close, *, op=None, high=None, low=None, **extra):
    op = op if op is not None else close
    return mark(index * 1440, index * 1440 + 60, open=op, close=close, high=high or max(op, close) + 1,
                low=low or min(op, close) - 1, volume=10, **extra)


def engine(payload, rows):
    return run_backtest(payload, rows, initial_cash=1000)


@pytest.mark.parametrize("value", [True, "30", float("nan"), float("inf"), float("-inf"), 10**400, None])
def test_bad_constants(value):
    payload = strategy()
    payload["entry"]["all"][0]["lt"][1] = constant(value)
    with pytest.raises(StrategyError, match="finite numeric constant"):
        validate_strategy_v2(payload)


def test_reject_same_close_or_absent_stop():
    payload = strategy()
    payload["execution"]["fill"] = "same_close"
    with pytest.raises(StrategyError, match="next_open"):
        validate_strategy_v2(payload)
    payload = strategy()
    payload["stop"] = {"kind": "none"}
    with pytest.raises(StrategyError, match="requires a stop"):
        validate_strategy_v2(payload)


def test_rsi_constant_validator_engine_and_cli(tmp_path, capsys):
    payload = strategy()
    rows = [day(0, 11), day(1, 10), day(2, 9), day(3, 9, op=9.1, low=8.5)]
    spec = load_strategy_v2(json.dumps(payload))
    assert validate_strategy_v2(spec.to_dict()) == spec
    result = engine(spec, rows)
    assert result.schema == "smartmoney_cub_backtest.v2"
    assert result.safety == SAFETY_DECLARATION
    assert result.open_positions[0]["signal_index"] == 2
    assert result.open_positions[0]["entry_time"] == rows[3]["bar_start_at"]
    input_path = tmp_path / "toy.json"
    input_path.write_text(json.dumps({"strategy": payload, "bars": rows, "initial_cash": 1000}))
    assert main(["backtest-v2", str(input_path)]) == 0
    assert json.loads(capsys.readouterr().out) == result.to_dict()


def atr_strategy():
    payload = strategy()
    payload["indicators"].extend([{"id": "atr", "kind": "atr", "source": "close", "period": 2},
                                  {"id": "atr_pct", "kind": "atr_pct", "source": "close", "period": 2}])
    payload["entry"]["all"].append({"lte": ["atr_pct", constant(4)]})
    payload["stop"] = {"kind": "atr_multiple", "value": 1}
    payload["sizing"] = {"kind": "risk_percent", "value": .01}
    return payload


def test_atr_and_sizing_frozen_before_fill_bar():
    bars = [day(0, 102), day(1, 101), day(2, 100), day(3, 100, op=101)]
    wide = [*bars[:3], day(3, 100, op=101, high=220, low=98.5)]
    a = engine(atr_strategy(), bars).open_positions[0]
    b = engine(atr_strategy(), wide).open_positions[0]
    assert a["stop_price"] == b["stop_price"] == 98
    assert a["quantity"] == b["quantity"] == 5
    delayed = deepcopy(bars)
    delayed[2]["available_at"] = delayed[2]["fetched_at"] = bars[3]["bar_end_at"]
    assert not engine(atr_strategy(), delayed).open_positions
    assert not engine(atr_strategy(), [*bars[:3], day(3, 100, op=97)]).open_positions


def test_t1_stop_latches_through_same_day_and_untradable_open():
    payload = atr_strategy()
    friday = day(2, 100, market="CN-A")
    next_open = day(5, 100, op=100, low=96, market="CN-A")
    second_bar = mark(5 * 1440 + 61, 5 * 1440 + 120, open=97, low=96, high=101, close=100,
                      volume=10, market="CN-A", session_id="alternate-label-same-day")
    sequence = [day(0, 102, market="CN-A"), day(1, 101, market="CN-A"), friday, next_open, second_bar]
    open_result = engine(payload, sequence)
    assert not open_result.trades
    assert open_result.open_positions[0]["status"] == "right_censored"
    assert open_result.open_positions[0]["barrier_latched"] is True
    blocked_open = day(6, 97, market="CN-A", exit_tradable=False)
    resumed_open = day(7, 102, op=103, market="CN-A")
    result = engine(payload, [*sequence, blocked_open, resumed_open])
    trade, = result.trades
    assert trade["hit_at"] == next_open["bar_end_at"]
    assert trade["first_sellable_at"] == blocked_open["bar_start_at"]
    assert trade["exit_time"] == resumed_open["bar_start_at"] and trade["exit_price"] == 103
    assert trade["exit_reason"] == "stop" and trade["barrier_latched"] is True


def test_stump_compilation_actual_entry_equivalence():
    template = strategy()
    rows = [day(index, 100 - index) for index in range(17)]
    episode, = rebuild_position_episodes([fill("1", "BUY", 15 * 1440, 85, 1)])
    extracted = extract_entry_features(episode, rows[:15])["values"]["rsi_14"]
    stump = DecisionStump("rsi_14", 30.0, "lte", 10, 12)
    candidate = compile_stump_to_dsl_v2(stump, template)
    spec = validate_strategy_v2(candidate)
    assert spec.to_dict() == candidate
    assert extracted == 0
    assert stump.signals(extracted) == rule_holds_v2(spec.entry, {"rsi_14": [extracted]}, 0)
    result = engine(candidate, rows)
    assert result.open_positions[0]["signal_index"] == 14
    assert result.open_positions[0]["entry_time"] == rows[15]["bar_start_at"]
    assert not engine(candidate, rows[:14]).open_positions
    declining_stump = DecisionStump("rsi_14", 30.0, "gt", 10, 12)
    assert not engine(compile_stump_to_dsl_v2(declining_stump, template), rows).open_positions
    with pytest.raises(StrategyError, match="ten samples"):
        compile_stump_to_dsl_v2(DecisionStump("rsi_14", 30, "lte", 9, 12), template)


def test_explicit_sellability_for_t0_market():
    payload = atr_strategy()
    sellable = (T0 + timedelta(days=4)).isoformat()
    rows = [day(0, 102), day(1, 101), day(2, 100), day(3, 100, low=96, first_sellable_at=sellable), day(4, 101)]
    trade, = engine(payload, rows).trades
    assert trade["first_sellable_at"] == trade["exit_time"] == sellable
    assert trade["exit_price"] == 101
