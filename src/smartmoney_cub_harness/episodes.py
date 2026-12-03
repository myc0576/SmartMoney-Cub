"""Offline position lifecycles using the fill ledger's Decimal FIFO conventions."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from smartmoney_cub_harness.fills import (
    DEFAULT_FEE_POLICY, Fill, _allocate_decimal, _coerce_fill, _dedupe_fills, _fill_total_fee,
)
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

ZERO = Decimal(0)


@dataclass(frozen=True)
class EntryContext:
    invalidation_price: float | None
    thesis: str
    tags: tuple[str, ...]
    regime: str


@dataclass(frozen=True)
class EpisodeFill:
    fill_id: str
    side: str
    trade_date: str
    at: datetime | None
    price: Decimal
    quantity: Decimal
    multiplier: Decimal
    fee: Decimal
    fee_basis: str

    @property
    def amount(self) -> Decimal:
        return self.price * self.quantity * self.multiplier


@dataclass(frozen=True)
class LotMatch:
    entry_index: int
    exit_index: int
    quantity: Decimal
    gross_pnl: Decimal
    fees: Decimal

    @property
    def net_pnl(self) -> Decimal:
        return self.gross_pnl - self.fees


@dataclass(frozen=True)
class PositionEpisode:
    episode_id: str
    account_id: str
    instrument_id: str
    currency: str
    direction: str
    market: str
    adjustment_basis: str
    status: str
    left_truncated: bool
    corporate_action_flag: bool
    entry_context: EntryContext | None
    entry_fills: tuple[EpisodeFill, ...]
    exit_fills: tuple[EpisodeFill, ...]
    matches: tuple[LotMatch, ...]
    scaling_in_count: int
    scaling_out_count: int
    remaining_quantity: Decimal | None
    net_pnl: Decimal | None
    gross_pnl: Decimal | None
    total_fees: Decimal
    fees_known: bool
    realized_fees: Decimal
    holding_seconds: float | None
    holding_days: int | None
    safety: str = SAFETY_DECLARATION

    @property
    def entry_at(self) -> datetime | None:
        return self.entry_fills[0].at if self.entry_fills else None

    @property
    def exit_at(self) -> datetime | None:
        return self.exit_fills[-1].at if self.exit_fills and self.status == "closed" else None

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(asdict(self), default=_json_value, allow_nan=False))


def _json_value(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported episode value: {type(value).__name__}")


@dataclass
class _Lot:
    index: int
    remaining: Decimal
    fee: Decimal


@dataclass
class _Lifecycle:
    key: tuple[str, str, str, str]
    episode_id: str
    market: str
    adjustment_basis: str
    entry_context: EntryContext | None
    left_truncated: bool = False
    corporate_action_flag: bool = False
    entries: list[EpisodeFill] = field(default_factory=list)
    exits: list[EpisodeFill] = field(default_factory=list)
    lots: deque[_Lot] = field(default_factory=deque)
    matches: list[LotMatch] = field(default_factory=list)

    def consume(self, execution: EpisodeFill, *, enforce_t1: bool) -> Decimal:
        remaining = execution.quantity
        remaining_fee = execution.fee
        while remaining and self.lots:
            lot = self.lots[0]
            entry = self.entries[lot.index]
            if enforce_t1 and entry.trade_date >= execution.trade_date:
                break
            quantity = min(lot.remaining, remaining)
            entry_fee = _allocate_decimal(lot.fee, quantity, lot.remaining)
            exit_fee = _allocate_decimal(remaining_fee, quantity, remaining)
            spread = execution.price * execution.multiplier - entry.price * entry.multiplier
            sign = 1 if self.key[-1] == "LONG" else -1
            self.matches.append(LotMatch(lot.index, len(self.exits) - 1, quantity, sign * spread * quantity,
                                         entry_fee + exit_fee))
            remaining -= quantity
            remaining_fee -= exit_fee
            lot.remaining -= quantity
            lot.fee -= entry_fee
            if not lot.remaining:
                self.lots.popleft()
        return remaining

    def freeze(self) -> PositionEpisode:
        closed = not self.lots
        known_boundary = closed and not self.left_truncated
        start = self.entries[0] if self.entries else None
        end = self.exits[-1] if self.exits else None
        seconds = days = None
        if known_boundary and start and end:
            days = (date.fromisoformat(end.trade_date) - date.fromisoformat(start.trade_date)).days
            if start.at is not None and end.at is not None and bool(start.at.tzinfo) == bool(end.at.tzinfo):
                seconds = (end.at - start.at).total_seconds()
        fees = sum((match.fees for match in self.matches), ZERO)
        gross = None if self.left_truncated else sum((match.gross_pnl for match in self.matches), ZERO)
        executions = self.entries + self.exits
        return PositionEpisode(
            self.episode_id, *self.key, self.market, self.adjustment_basis,
            "closed" if closed else "open_right_censored", self.left_truncated,
            self.corporate_action_flag, self.entry_context, tuple(self.entries),
            tuple(self.exits), tuple(self.matches), max(0, len(self.entries) - 1),
            len(self.exits) - int(closed and bool(self.exits)),
            None if self.left_truncated else sum((lot.remaining for lot in self.lots), ZERO),
            gross - fees if gross is not None else None, gross,
            sum((execution.fee for execution in executions), ZERO),
            all(execution.fee_basis == "actual" for execution in executions),
            fees, seconds, days,
        )


def _fill_time(fill: Fill) -> datetime | None:
    if not fill.trade_time or fill.time_precision == "date":
        return None
    moment = datetime.fromisoformat(f"{fill.trade_date}T{fill.trade_time.replace('Z', '+00:00')}")
    if moment.tzinfo is None and fill.timezone not in ("", "unknown"):
        moment = moment.replace(tzinfo=ZoneInfo(fill.timezone))
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment


def rebuild_position_episodes(
    records: Iterable[dict[str, Any]], *, market: str = "UNKNOWN",
    market_policy: str | None = None, fee_policy: dict[str, Any] | None = None,
    allow_shorts: bool = False, issues: list[dict[str, Any]] | None = None,
) -> tuple[PositionEpisode, ...]:
    """Rebuild full episodes from raw journal rows; open PnL includes realized matches only.

    Explicit left_truncated flags and unmatched closes record unknown opening
    inventory. Their observed boundary may close, but full PnL stays unknown.
    Corporate actions are flagged for review without manufacturing a cost basis
    or restating historical quantities. Declared fees remain distinguishable
    from estimates and from fees absent in the journal.
    """
    diagnostics = issues if issues is not None else []
    policy = {**DEFAULT_FEE_POLICY, **(fee_policy or {})}
    metadata: dict[int, dict[str, Any]] = {}
    times: dict[int, datetime | None] = {}
    fills = []
    for index, raw in enumerate(records, 1):
        try:
            fill = _coerce_fill({"market": market, **raw}, index, diagnostics)
            if fill is None:
                continue
            fill.market = fill.market.strip().upper()
            date.fromisoformat(fill.trade_date)
            times[index] = _fill_time(fill)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            diagnostics.append({"code": "invalid_fill", "severity": "error", "row": index, "detail": str(exc)})
            continue
        metadata[index] = raw
        fills.append(fill)

    def chronology(fill: Fill) -> tuple[datetime, int]:
        moment = times[fill.source_row]
        fallback = datetime.fromisoformat(fill.trade_date)
        return (moment.replace(tzinfo=None) if moment is not None else fallback, fill.source_row)

    active: dict[tuple[str, str, str, str], _Lifecycle] = {}
    completed = []
    for fill in sorted(_dedupe_fills(fills, diagnostics), key=chronology):
        raw = metadata[fill.source_row]
        short = (fill.side, fill.position_effect) in {("SELL", "OPEN"), ("BUY", "CLOSE")}
        if short and not allow_shorts:
            diagnostics.append({"code": "shorts_disabled", "severity": "error", "fill_id": fill.fill_id})
            continue
        opening = (fill.side == "BUY") != short
        key = (fill.account_id, fill.instrument_id, fill.currency, "SHORT" if short else "LONG")
        lifecycle = active.get(key)
        if lifecycle is None:
            identity = json.dumps([*key, fill.fill_id, fill.datetime_text, str(fill.price_decimal),
                                   str(fill.quantity_decimal), str(fill.multiplier_decimal), fill.position_effect])
            episode_id = "EP-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
            context = None
            left_truncated = not opening or raw.get("left_truncated") is True
            if opening and not left_truncated:
                invalidation = fill.invalidation_price
                if invalidation is not None and not math.isfinite(invalidation):
                    invalidation = None
                context = EntryContext(invalidation, fill.thesis, tuple(tag for tag in fill.tags if isinstance(tag, str)),
                                       fill.regime)
            lifecycle = _Lifecycle(key, episode_id, fill.market, str(raw.get("adjustment_basis") or "unadjusted"),
                                   context, left_truncated)
            active[key] = lifecycle
        lifecycle.corporate_action_flag |= (raw.get("corporate_action_flag") is True
                                            or bool(raw.get("corporate_action"))
                                            or lifecycle.adjustment_basis != str(raw.get("adjustment_basis") or "unadjusted"))
        lifecycle.left_truncated |= raw.get("left_truncated") is True
        if lifecycle.left_truncated:
            lifecycle.entry_context = None
        fee, estimated = _fill_total_fee(fill, policy)
        basis = "estimated" if estimated else "actual" if fill.fee_known and fee.is_finite() else "unknown"
        execution = EpisodeFill(fill.fill_id, fill.side, fill.trade_date, times[fill.source_row], fill.price_decimal,
                                fill.quantity_decimal, fill.multiplier_decimal, fee if fee.is_finite() else ZERO, basis)
        if opening:
            lifecycle.lots.append(_Lot(len(lifecycle.entries), execution.quantity, execution.fee))
            lifecycle.entries.append(execution)
            continue
        lifecycle.exits.append(execution)
        remaining = lifecycle.consume(execution, enforce_t1=not short and fill.market == "CN-A" and market_policy != "none")
        if remaining:
            lifecycle.left_truncated = True
            lifecycle.entry_context = None
            code = "t_plus_one_violation" if lifecycle.lots else "unknown_opening_inventory"
            diagnostics.append({"code": code, "severity": "error", "fill_id": fill.fill_id,
                                "unmatched_quantity": str(remaining)})
        if not lifecycle.lots:
            completed.append(lifecycle.freeze())
            del active[key]
    completed.extend(lifecycle.freeze() for lifecycle in active.values())
    return tuple(completed)
