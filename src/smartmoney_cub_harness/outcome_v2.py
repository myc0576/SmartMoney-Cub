"""Offline scientific outcome calculation from a frozen local JSON slice.

A market slice declares its instrument, market, currency, timezone,
adjustment_basis, calendar_version, cost_model_version and observation_asof.
The ordered sessions inventory lists session_id, open_at and close_at,
including history and the evaluation window. Full daily PIT rows with OHLC go
in history or bars. Suspensions use session_status="suspended"; an absent row
in an elapsed session is missing data. Only bars can carry execution flags.

A simulated cost_model supplies buy_bps and sell_bps and can add quantity,
commission_bps, minimum_commission, transfer_fee_bps and sell_stamp_tax_bps.
Matching real fills can supply actual_fills.entry and actual_fills.exit with
quantity, price and positive-direction net_cash. A benchmark slice supplies
entry/exit PIT price marks for the exact exposure boundaries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from smartmoney_cub_harness.evidence_signing import canonical_bytes
from smartmoney_cub_harness.local_files import atomic_write_bytes
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

OUTCOME_SCHEMA = "smartmoney_cub_outcome.v2"
PREVIEW_ONLY = "phase1_scoring_preview_only"
EVALUATOR_SCHEMA = "smartmoney_cub_evaluation.v2"
VERSIONS = {
    "outcome_version": "v2",
    "evaluator_version": "v2",
    "policy_version": "triple_barrier.v1",
    "cost_model_version": "execution_costs.v1",
    "calendar_version": "market_sessions.v1",
}
VERIFIED_AVAILABILITY = frozenset({
    "exchange_close_confirmed", "verified_feed_timestamp", "explicit_pit_fixture",
})
PIT_FIELDS = frozenset({
    "instrument_id", "market", "timezone", "session_id", "bar_start_at", "bar_end_at",
    "available_at", "availability_basis", "fetched_at", "data_revision",
    "adjustment_basis", "source", "quality",
})
_CACHE_PIT_FIELDS = frozenset({"available_at", "data_revision", "adjustment_basis"})


def finite_number(value: Any) -> bool:
    return type(value) in (int, float) and -float("inf") < value < float("inf")


def _number(value: Any, field: str, *, positive: bool = False) -> float:
    if not finite_number(value) or (value <= 0 if positive else value < 0):
        raise ValueError(f"invalid_number:{field}")
    return value


def _text(payload: dict, field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing_or_invalid_field:{field}")
    return value


def _time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected timezone-aware ISO-8601 timestamp")
    dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if dt.utcoffset() is None or "T" not in value:
        raise ValueError("expected timezone-aware ISO-8601 timestamp")
    return dt


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ValueError(f"invalid_market_timezone:{name}") from None


def _local_time(value: Any, zone: ZoneInfo) -> datetime:
    dt = _time(value)
    if dt.utcoffset() != dt.astimezone(zone).utcoffset():
        raise ValueError("market_timestamp_timezone_mismatch")
    return dt


def validate_pit_row(
    row: dict[str, Any], decision_asof: str | datetime, *, allow_estimated_cache: bool = False,
) -> dict[str, Any]:
    """Validate a fully identified historical row and its availability at the given cutoff."""
    if not isinstance(row, dict):
        raise ValueError("PIT row must be an object")
    missing = {field for field in PIT_FIELDS if row.get(field) is None or row[field] == ""}
    if allow_estimated_cache and missing & _CACHE_PIT_FIELDS:
        return {**row, "fidelity": "estimated_cache", "promotion_eligible": False}
    if missing:
        raise ValueError("missing_pit_fields:" + ",".join(sorted(missing)))
    for field in PIT_FIELDS - {"bar_start_at", "bar_end_at", "available_at", "fetched_at"}:
        _text(row, field)
    zone = _zone(row["timezone"])
    start = _local_time(row["bar_start_at"], zone)
    end = _local_time(row["bar_end_at"], zone)
    available = _time(row["available_at"])
    fetched = _time(row["fetched_at"])
    asof = _time(decision_asof) if isinstance(decision_asof, str) else decision_asof
    if not isinstance(asof, datetime) or asof.utcoffset() is None:
        raise ValueError("expected timezone-aware decision_asof")
    if row["availability_basis"] not in VERIFIED_AVAILABILITY:
        raise ValueError("unverified_availability_basis")
    if not start < end <= available <= fetched:
        raise ValueError("invalid_pit_time_order")
    if available > asof:
        raise ValueError("future_leakage:available_at")
    return {**row, "fidelity": "strict_pit"}


@dataclass(frozen=True)
class _Session:
    session_id: str
    open_at: datetime
    close_at: datetime


def _calendar(market: dict) -> dict[str, _Session]:
    zone = _zone(_text(market, "timezone"))
    sessions = {}
    previous_close = None
    for row in market["sessions"]:
        session_id = _text(row, "session_id")
        start = _local_time(row.get("open_at"), zone)
        end = _local_time(row.get("close_at"), zone)
        if start >= end or session_id in sessions or (previous_close is not None and start <= previous_close):
            raise ValueError("invalid_or_unsorted_calendar_session")
        sessions[session_id] = _Session(session_id, start, end)
        previous_close = end
    if not sessions:
        raise ValueError("empty_market_calendar")
    return sessions


def _bar_identity(row: dict, market: dict, session: _Session) -> None:
    if any(row[field] != market[field] for field in ("instrument_id", "market", "timezone", "adjustment_basis")):
        raise ValueError("pit_row_identity_mismatch")
    if _time(row["bar_start_at"]) != session.open_at or _time(row["bar_end_at"]) != session.close_at:
        raise ValueError("daily_pit_row_must_match_calendar_session")


def _prices(row: dict) -> tuple[float, float, float, float]:
    op, high, low, close = (_number(row.get(field), field, positive=True) for field in ("open", "high", "low", "close"))
    if low > min(op, close) or high < max(op, close):
        raise ValueError("inconsistent_bar_prices")
    return op, high, low, close


def _decision_features(
    market: dict, calendar: dict[str, _Session], asof: datetime,
) -> tuple[dict[str, Any], float | None]:
    history: dict[str, tuple[float, float, float, float]] = {}
    fidelity = "strict_pit"
    # Strictly validate historical availability before any price contributes.
    for row in market["history"]:
        checked = validate_pit_row(row, asof, allow_estimated_cache=True)
        if checked["fidelity"] == "estimated_cache":
            fidelity = "estimated_cache"
            continue
        session_id = checked["session_id"]
        if session_id in history or session_id not in calendar:
            raise ValueError("invalid_history_session")
        _bar_identity(checked, market, calendar[session_id])
        history[session_id] = _prices(checked)

    prices = [history[session_id] for session_id in calendar if session_id in history]
    atr_pct = None
    if len(prices) >= 14:
        ranges = []
        for index, (_, high, low, _) in enumerate(prices):
            previous = prices[index - 1][-1] if index else None
            ranges.append(max(high - low, abs(high - previous), abs(low - previous)) if previous else high - low)
        atr = math.fsum(ranges[:14]) / 14
        for true_range in ranges[14:]:
            atr = (13 * atr + true_range) / 14
        atr_pct = atr / prices[-1][-1] * 100
    volatility = None
    if len(prices) >= 21:
        returns = [right[-1] / left[-1] - 1 for left, right in zip(prices[-21:], prices[-20:])]
        mean = math.fsum(returns) / 20
        volatility = math.sqrt(math.fsum((value - mean)**2 for value in returns) / 19) * 100
    return {
        "decision_asof": asof.isoformat(),
        "decision_reference_price": prices[-1][-1] if prices else None,
        "atr_pct_t0": _rounded(atr_pct),
        "realized_volatility_20_pct": _rounded(volatility),
        "fidelity": fidelity,
    }, atr_pct


def _rounded(value: float | None) -> float | None:
    if value is None:
        return None
    if not finite_number(value):
        raise ValueError("nonfinite_outcome")
    return round(value, 4)


def _risk(decision: dict, reference: float | None, atr_pct: float | None) -> tuple:
    invalidation = decision.get("invalidation_price")
    if invalidation is None and reference and decision.get("enable_atr_fallback") is True and atr_pct and atr_pct > 0:
        invalidation = reference * (1 - 1.5 * (atr_pct / 100))
        if 0 < invalidation < reference:
            return invalidation, 1.5 * atr_pct
    elif reference and finite_number(invalidation) and 0 < invalidation < reference:
        return invalidation, (reference - invalidation) / reference * 100
    return None, None


def _outcome_bars(
    market: dict, calendar: dict[str, _Session], asof: datetime, observed_at: datetime,
) -> dict[str, dict]:
    bars = {}
    for row in market["bars"]:
        if not isinstance(row, dict):
            raise ValueError("PIT row must be an object")
        session_id = _text(row, "session_id")
        if session_id in bars or session_id not in calendar or calendar[session_id].open_at <= asof:
            raise ValueError("invalid_outcome_session")
        checked = validate_pit_row(row, _time(row.get("available_at")))
        _bar_identity(checked, market, calendar[session_id])
        status = row.get("session_status", "trading")
        if status not in ("trading", "suspended", "data_missing"):
            raise ValueError("invalid_session_status")
        for field in ("limit_down_locked", "limit_up_locked"):
            if field in row and type(row[field]) is not bool:
                raise ValueError(f"invalid_execution_flag:{field}")
        if status == "trading":
            _prices(row)
        if _time(row["available_at"]) <= observed_at:
            bars[session_id] = row
        else:
            status = "data_missing" if calendar[session_id].close_at <= observed_at else "unobserved"
            bars[session_id] = {"session_status": status}
    return bars


def _hit(row: dict, session: _Session, lower: float, upper: float, *, at_close: bool) -> tuple:
    op, high, low, close = _prices(row)
    if at_close:
        op = high = low = close
    instant = session.close_at if at_close else session.open_at
    if op <= lower:
        return "lower_sl", instant, op
    if op >= upper:
        return "upper_tp", instant, op
    # Daily bars cannot establish the intraday ordering. Use session close as
    # the observation timestamp for an intraday touch and stop-loss priority.
    if low <= lower:
        return "lower_sl", session.close_at, lower
    if high >= upper:
        return "upper_tp", session.close_at, upper
    return None, None, None


def _simulated_net(market: dict, entry: float, exit_price: float) -> float:
    cost = market["cost_model"]
    quantity = _number(cost.get("quantity", 1), "quantity", positive=True)

    def fees(price: float, side: str) -> float:
        notional = price * quantity
        friction = _number(cost.get(f"{side}_bps"), f"{side}_bps")
        commission = _number(cost.get("commission_bps", 0), "commission_bps")
        minimum = _number(cost.get("minimum_commission", 0), "minimum_commission")
        transfer = _number(cost.get("transfer_fee_bps", 0), "transfer_fee_bps")
        tax = _number(cost.get("sell_stamp_tax_bps", 0), "sell_stamp_tax_bps")
        if side != "sell" or market["market"] != "CN-A":
            tax = 0
        return max(minimum, notional * commission / 10_000) + notional * (friction + transfer + tax) / 10_000

    return ((exit_price * quantity - fees(exit_price, "sell")) /
            (entry * quantity + fees(entry, "buy")) - 1) * 100


def _actual_returns(market: dict, entry_at: str, exit_at: str) -> tuple[float, float]:
    fills = market["actual_fills"]
    buy, sell = fills["entry"], fills["exit"]
    for fill, expected in ((buy, entry_at), (sell, exit_at)):
        if (
            _time(fill.get("filled_at")) != _time(expected)
            or fill.get("instrument_id") != market["instrument_id"]
            or fill.get("currency") != market["currency"]
            or fill.get("adjustment_basis") != market["adjustment_basis"]
        ):
            raise ValueError("actual_fill_exposure_mismatch")
    if _number(buy.get("quantity"), "entry quantity", positive=True) != _number(
        sell.get("quantity"), "exit quantity", positive=True
    ):
        raise ValueError("actual_fill_quantity_mismatch")
    buy_price = _number(buy.get("price"), "buy price", positive=True)
    sell_price = _number(sell.get("price"), "sell price", positive=True)
    buy_net = _number(buy.get("net_cash"), "buy net_cash", positive=True)
    sell_net = _number(sell.get("net_cash"), "sell net_cash")
    quantity = buy["quantity"]
    gross_buy, gross_sell = quantity * buy_price, quantity * sell_price
    if (
        (buy_net < gross_buy and not math.isclose(buy_net, gross_buy, rel_tol=1e-12))
        or (sell_net > gross_sell and not math.isclose(sell_net, gross_sell, rel_tol=1e-12))
    ):
        raise ValueError("invalid_actual_fill_net_cash")
    return (sell_price / buy_price - 1) * 100, (sell_net / buy_net - 1) * 100


def _benchmark_return(
    benchmark: dict | None, market: dict, entry_at: str, exit_at: str, observed_at: datetime,
) -> float | None:
    if benchmark is None:
        return None
    if any(benchmark.get(key) != market[key] for key in ("currency", "adjustment_basis")):
        return None
    prices = []
    for key, moment in (("entry", entry_at), ("exit", exit_at)):
        mark = benchmark.get(key)
        if mark is None:
            return None
        validate_pit_row(mark, _time(mark.get("available_at")))
        if (
            _time(mark["bar_end_at"]) != _time(moment)
            or _time(mark["available_at"]) > observed_at
            or mark["instrument_id"] != _text(benchmark, "instrument_id")
            or mark["adjustment_basis"] != market["adjustment_basis"]
        ):
            return None
        prices.append(_number(mark.get("price"), "benchmark_price", positive=True))
    return (prices[1] / prices[0] - 1) * 100


def _resolve(
    result: dict, market: dict, benchmark: dict | None, sessions: list[_Session],
    bars: dict[str, dict], lower: float, upper: float, risk_pct: float,
    atr_pct: float | None, observed_at: datetime,
) -> None:
    n = result["horizon_trading_days"]
    entry_session = sessions[0]
    first_sellable = sessions[1:2] if market["market"] == "CN-A" else sessions[:1]
    if first_sellable:
        result["first_sellable_at"] = first_sellable[0].open_at.isoformat()
    events = [
        (session, bars.get(session.session_id, {
            "session_status": "data_missing" if session.close_at <= observed_at else "unobserved",
        }))
        for session in sessions[:n]
    ]
    result["sessions"] = [
        {"session_id": session.session_id, "session_status": row.get("session_status", "trading")}
        for session, row in events
    ]
    entry = events[0][1]
    status = entry.get("session_status", "trading")
    if status != "trading":
        result["execution_status"] = result["exit_status"] = status
        return
    at_close = result["precision"] == "vwap_ref"
    if at_close:
        if (
            entry.get("turnover_currency") != market["currency"]
            or entry.get("volume_unit") != "shares"
            or entry.get("turnover") is None
            or entry.get("volume") is None
        ):
            result["execution_status"] = "unavailable"
            return
        entry_price = _number(entry["turnover"], "turnover", positive=True) / _number(
            entry["volume"], "volume", positive=True
        )
        if not entry["low"] <= entry_price <= entry["high"]:
            raise ValueError("inconsistent_session_vwap")
    else:
        entry_price = entry["open"]
    entry_at = entry_session.close_at if at_close else entry_session.open_at
    result.update(entry_reference=entry_at.isoformat(), entry_reference_price=entry_price)
    if market["market"] != "CN-A":
        result["first_sellable_at"] = entry_at.isoformat()
    barrier = result["triple_barrier"]
    if entry_price <= lower:
        result["execution_status"] = "gapped_past_invalidation" if not at_close else "entry_unfillable"
        barrier["hit"] = "unfillable"
        return
    if entry.get("limit_up_locked") is True:
        result["execution_status"] = "entry_unfillable"
        barrier["hit"] = "unfillable"
        return

    result.update(tradable=True, execution_status="entered")
    label_available = _time(entry["available_at"])
    sellable_at = _time(result["first_sellable_at"]) if result["first_sellable_at"] else None
    exit_at = exit_price = None
    for index, (session, row) in enumerate(events):
        status = row.get("session_status", "trading")
        if status == "data_missing":
            result["exit_status"] = "data_missing"
            return
        if status == "unobserved":
            break
        label_available = max(label_available, _time(row["available_at"]))
        if status == "suspended":
            if index == n - 1 and barrier["hit"] is None:
                barrier.update(hit="vertical_time", hit_at=session.close_at.isoformat())
            continue
        locked = row.get("limit_down_locked") is True
        if barrier["hit"] is not None:
            if sellable_at is not None and session.open_at >= sellable_at and not locked:
                exit_at, exit_price = session.open_at, row["open"]
                break
            continue
        hit, hit_at, price = _hit(row, session, lower, upper, at_close=at_close and index == 0)
        if hit is None and index == n - 1:
            hit, hit_at, price = "vertical_time", session.close_at, row["close"]
        if hit is not None:
            barrier.update(hit=hit, hit_at=hit_at.isoformat())
            if locked or sellable_at is None or hit_at < sellable_at:
                result["barrier_latched"] = True
            else:
                exit_at, exit_price = hit_at, price
                break

    if exit_at is None:
        result["exit_status"] = "right_censored"
        return
    exit_time = exit_at.isoformat()
    if result["cost_basis"] == "actual_net_fill":
        gross, net = _actual_returns(market, result["entry_reference"], exit_time)
        result["entry_fill_price"] = market["actual_fills"]["entry"]["price"]
        exit_price = market["actual_fills"]["exit"]["price"]
    else:
        result["entry_fill_price"] = entry_price
        gross = (exit_price / entry_price - 1) * 100
        net = _simulated_net(market, entry_price, exit_price)
    benchmark_pct = _benchmark_return(benchmark, market, result["entry_reference"], exit_time, observed_at)
    excess = net - benchmark_pct if benchmark_pct is not None else None
    result.update(
        exit_status="filled", earliest_fill_at=exit_time, exit_time=exit_time, exit_price=exit_price,
        label_available_at=label_available.isoformat(), gross_return_pct=_rounded(gross),
        net_return_pct=_rounded(net), benchmark_return_pct=_rounded(benchmark_pct),
        net_excess_return_pct=_rounded(excess), r_multiple=_rounded(net / risk_pct),
        risk_scaled_excess=_rounded(excess / (atr_pct * math.sqrt(n))) if excess is not None and atr_pct else None,
    )


def compute_outcome_v2(
    decision: dict, market_slice: dict, *, horizon: str, decision_asof: str, benchmark_slice: dict | None = None,
) -> dict[str, Any]:
    """Compute v2 from local, dated input. Exit-fill fields never enter the PIT snapshot."""
    if horizon not in ("d1", "d3"):
        raise ValueError("horizon must be d1 or d3")
    market = market_slice
    if (
        market.get("calendar_version") != VERSIONS["calendar_version"]
        or market.get("cost_model_version") != VERSIONS["cost_model_version"]
        or market.get("safety") != SAFETY_DECLARATION
        or (benchmark_slice is not None and benchmark_slice.get("safety") != SAFETY_DECLARATION)
    ):
        raise ValueError("unsupported_slice_version_or_safety")
    for key in ("instrument_id", "market", "currency", "adjustment_basis"):
        _text(market, key)
    if decision.get("instrument_id", market["instrument_id"]) != market["instrument_id"]:
        raise ValueError("decision_instrument_mismatch")
    precision = market.get("precision", "next_open_sim")
    if precision not in ("next_open_sim", "vwap_ref"):
        raise ValueError("unsupported_outcome_precision")
    asof = _time(decision_asof)
    observed_at = _time(market.get("observation_asof"))
    if observed_at < asof:
        raise ValueError("observation_precedes_decision")
    calendar = _calendar(market)
    context, atr_pct = _decision_features(market, calendar, asof)
    lower, risk_pct = _risk(decision, context["decision_reference_price"], atr_pct)
    upper = context["decision_reference_price"] * (1 + 2 * (risk_pct / 100)) if risk_pct else None
    sessions = [session for session in calendar.values() if session.open_at > asof]
    bars = _outcome_bars(market, calendar, asof, observed_at)
    result = {
        "schema": OUTCOME_SCHEMA, **VERSIONS, "safety": SAFETY_DECLARATION,
        "horizon": horizon, "horizon_trading_days": int(horizon[1]), "precision": precision,
        "instrument_id": market["instrument_id"], "market": market["market"], "currency": market["currency"],
        "adjustment_basis": market["adjustment_basis"], "observation_asof": observed_at.isoformat(),
        **context, "initial_risk_pct": _rounded(risk_pct), "signal_time": asof.isoformat(),
        "entry_reference": None, "entry_reference_price": None, "entry_fill_price": None, "first_sellable_at": None,
        "earliest_fill_at": None, "exit_time": None, "exit_price": None, "label_available_at": None,
        "triple_barrier": {"lower_sl": lower, "upper_tp": upper, "hit": None, "hit_at": None},
        "tradable": False, "barrier_latched": False, "sessions": [],
        "execution_status": "indeterminate", "exit_status": "indeterminate",
        "cost_basis": "actual_net_fill" if "actual_fills" in market else "simulated_estimate",
        "gross_return_pct": None, "net_return_pct": None, "benchmark_return_pct": None,
        "net_excess_return_pct": None, "risk_scaled_excess": None, "r_multiple": None,
        "promotion_eligible": False, "promotion_eligibility_reason": PREVIEW_ONLY,
    }
    if risk_pct is not None and sessions:
        _resolve(result, market, benchmark_slice, sessions, bars, lower, upper, risk_pct, atr_pct, observed_at)
    elif risk_pct is not None:
        result["execution_status"] = result["exit_status"] = "data_missing"
    return result


def write_outcome_v2(run: Path, result: dict, market_bytes: bytes, benchmark_bytes: bytes | None) -> Path:
    """Freeze the exact input inventory alongside the canonical outcome."""
    atomic_write_bytes(run / "market_slice.json", market_bytes)
    benchmark = run / "benchmark_slice.json"
    if benchmark_bytes is not None:
        atomic_write_bytes(benchmark, benchmark_bytes)
    else:
        benchmark.unlink(missing_ok=True)
    target = run / "outcome_v2.json"
    atomic_write_bytes(target, canonical_bytes(result))
    return target
