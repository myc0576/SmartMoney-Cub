"""Version 2 simulator. Shared bookkeeping lives in the frozen v1 engine."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Mapping

from smartmoney_cub_harness.outcome_v2 import _number, _prices, _time, finite_number, validate_pit_row
from smartmoney_cub_harness.trader.backtest.dsl import StrategyError
from smartmoney_cub_harness.trader.backtest.dsl_v2 import (
    StrategySpecV2, indicator_series_v2, rule_holds_v2, validate_strategy_v2,
)
from smartmoney_cub_harness.trader.backtest.engine import (
    LONG, BacktestResult, _Engine, _PendingOrder, _Position, _apply_slippage,
    _barrier_price, _fee, _levels_from, _money, _price,
)

BACKTEST_SCHEMA_V2 = "smartmoney_cub_backtest.v2"


@dataclass(frozen=True)
class _PITBar:
    open_time: str
    opened: datetime
    closed: datetime
    available: datetime
    session_id: str
    market: str
    first_sellable_at: datetime | None
    entry_tradable: bool
    exit_tradable: bool
    open: float
    high: float
    low: float
    close: float
    volume: float


def _bars(rows: Iterable[dict], symbol: str) -> list[_PITBar]:
    result = []
    identity = None
    closed_sessions = set()
    for row in rows:
        validate_pit_row(row, row.get("available_at"))
        signature = tuple(row[key] for key in ("instrument_id", "market", "timezone", "adjustment_basis"))
        if (identity is not None and identity != signature) or signature[0] != symbol:
            raise ValueError("v2 bars must share strategy symbol, market, timezone and adjustment basis")
        identity = signature
        opened = _time(row["bar_start_at"])
        closed = _time(row["bar_end_at"])
        available = _time(row["available_at"])
        session = row["session_id"]
        if result:
            previous = result[-1]
            if previous.closed > opened or previous.available > available:
                raise ValueError("v2 bars must have ordered, nonoverlapping exposure and ordered availability")
            if previous.session_id != session:
                closed_sessions.add(previous.session_id)
        if session in closed_sessions:
            raise ValueError("v2 session IDs must not recur after a new session")
        first_sellable = _time(row["first_sellable_at"]) if row.get("first_sellable_at") is not None else None
        if first_sellable is not None and first_sellable < opened:
            raise ValueError("first_sellable_at must be on or after entry open")
        flags = [row.get(key, True) for key in ("entry_tradable", "exit_tradable")]
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("tradability flags must be booleans")
        result.append(_PITBar(row["bar_start_at"], opened, closed, available, session, row["market"].upper(),
                              first_sellable, *flags, *_prices(row), _number(row.get("volume"), "volume")))
    return result


@dataclass
class _EntryIntent(_PendingOrder):
    quantity: int
    stop: float
    target: float | None
    risk: float


@dataclass
class _PositionV2(_Position):
    signal_index: int
    first_sellable_at: datetime | None
    hit_at: datetime | None = None
    latched_reason: str | None = None


def run_backtest_v2(
    spec: StrategySpecV2 | Mapping[str, Any], bars: Iterable[dict], *,
    initial_cash: float, fees_bps: float = 0.0, slippage_bps: float = 0.0,
) -> BacktestResult:
    """Accept explicit strict PIT OHLCV rows and simulate long-only next-open entries.

    Intraday bars share a session_id. CN-A enforces the next session even if an
    explicit first_sellable_at is earlier. Absent opens and blocked exits do
    not provide executable prices; the first eligible observed open wins.
    """
    strategy = validate_strategy_v2(spec.to_dict() if isinstance(spec, StrategySpecV2) else spec)
    for name, value in (("initial_cash", initial_cash), ("fees_bps", fees_bps), ("slippage_bps", slippage_bps)):
        if not finite_number(value) or value < 0 or (name == "initial_cash" and value == 0):
            raise StrategyError(name, "expected a valid finite cash or cost")
    if slippage_bps >= 10000:
        raise StrategyError("slippage_bps", "expected less than 10000 bps")
    return _EngineV2(strategy, _bars(bars, strategy.base.universe.symbol),
                     float(initial_cash), float(fees_bps), float(slippage_bps)).run()


class _EngineV2(_Engine):
    def __init__(self, strategy: StrategySpecV2, bars: list[_PITBar], initial_cash: float,
                 fees_bps: float, slippage_bps: float) -> None:
        # Keep the shared bookkeeping while avoiding v1 indicator dispatch.
        self.strategy = strategy.base
        self.rules = strategy
        self.bars = bars
        self.initial_cash = self.cash = initial_cash
        self.fees_bps = fees_bps
        self.slippage_bps = slippage_bps
        self.position: _PositionV2 | None = None
        self.pending: _PendingOrder | None = None
        self.trades = []
        self.equity_curve = []
        self.exposure_bars = 0
        self.series = indicator_series_v2(strategy.base.indicators, bars)
        self.min_bars = strategy.base.filters.min_bars
        self.session_starts = [index for index, bar in enumerate(bars)
                               if index == 0 or (bar.opened.date() > bars[index - 1].opened.date()
                                                 and bar.session_id != bars[index - 1].session_id)]

    def run(self) -> BacktestResult:
        return replace(super().run(), schema=BACKTEST_SCHEMA_V2)

    def _signal(self, index: int, bar: _PITBar) -> None:
        if self.pending is not None:
            return
        if self.position is not None:
            if self.position.latched_reason is None and rule_holds_v2(self.rules.exit, self.series, index):
                self.pending = _PendingOrder("exit", index)
            return
        if index < self.min_bars or not rule_holds_v2(self.rules.entry, self.series, index):
            return
        stop, target, risk = _levels_from(self.strategy, self.series, index, bar.close)
        if stop is None or risk is None or risk <= 0:
            return
        quantity = self._size(bar.close, risk)
        if quantity > 0:
            self.pending = _EntryIntent("entry", index, quantity, stop, target, risk)

    def _sellable(self, bar: _PITBar) -> bool:
        return (bar.exit_tradable and self.position.first_sellable_at is not None
                and bar.opened >= self.position.first_sellable_at)

    def _fill_pending(self, index: int, bar: _PITBar) -> None:
        if self.position is not None and self.position.latched_reason and self._sellable(bar):
            self._close_position(index, bar.open, bar.open_time, reason=self.position.latched_reason)
            return
        order = self.pending
        if order is None or index <= order.signal_index:
            return
        if self.bars[order.signal_index].available > bar.opened:
            if order.kind == "entry":
                self.pending = None
            return
        if order.kind == "exit":
            if self._sellable(bar):
                self._close_position(index, bar.open, bar.open_time, reason="exit_signal")
            return
        self.pending = None
        if not bar.entry_tradable:
            return
        self._open_v2(order, index, bar)

    def _open_v2(self, order: _EntryIntent, index: int, bar: _PITBar) -> None:
        price = _price(_apply_slippage(bar.open, LONG, is_entry=True, slippage_bps=self.slippage_bps))
        notional = price * order.quantity
        fee = _money(_fee(notional, self.fees_bps))
        if bar.open <= order.stop or price <= order.stop or notional + fee > self.cash:
            return
        sellable = bar.first_sellable_at or bar.opened
        if bar.market == "CN-A":
            next_session = bisect_right(self.session_starts, index)
            explicit = bar.first_sellable_at
            if explicit is not None and explicit.astimezone(bar.opened.tzinfo).date() <= bar.opened.date():
                explicit = None
            observed = (self.bars[self.session_starts[next_session]].opened
                        if next_session < len(self.session_starts) else None)
            sellable = max(explicit, observed) if explicit and observed else explicit or observed
        self.cash -= notional + fee
        self.position = _PositionV2(LONG, order.quantity, price, index, bar.open_time, fee, order.stop,
                                    order.target, order.risk, order.signal_index, sellable)

    def _exit_on_barrier(self, index: int, bar: _PITBar) -> None:
        position = self.position
        if position.latched_reason:
            return
        # A known opening move precedes an ambiguous intrabar high/low tie.
        if bar.open <= position.stop_price:
            barrier = (bar.open, "stop")
        elif position.target_price is not None and bar.open >= position.target_price:
            barrier = (bar.open, "target")
        else:
            barrier = _barrier_price(position, bar)
        if barrier is None:
            return
        price, reason = barrier
        crossed_open = bar.open <= position.stop_price or (
            position.target_price is not None and bar.open >= position.target_price)
        position.hit_at = bar.opened if crossed_open else bar.closed
        if not self._sellable(bar):
            position.latched_reason = reason
            return
        self._close_position(index, price, position.hit_at.isoformat(), reason=reason)

    def _close_position(self, index: int, raw_price: float, exit_time: Any, *, reason: str) -> None:
        position = self.position
        audit = self._audit(position)
        super()._close_position(index, raw_price, exit_time, reason=reason)
        self.trades[-1].update(audit)
        self.pending = None

    def _open_positions(self) -> list[dict[str, Any]]:
        rows = super()._open_positions()
        if rows:
            rows[0].update(self._audit(self.position), status="right_censored")
        return rows

    def _audit(self, position: _PositionV2) -> dict:
        return {
            "signal_index": position.signal_index, "signal_time": self.bars[position.signal_index].available.isoformat(),
            "first_sellable_at": position.first_sellable_at.isoformat() if position.first_sellable_at else None,
            "hit_at": position.hit_at.isoformat() if position.hit_at else None,
            "barrier_latched": position.latched_reason is not None, "stop_price": position.stop_price,
        }
