"""Offline attribution. Each capability has its own inputs and denominator.

Evidence is keyed by episode_id and uses Phase 1 PIT rows. The report's
observation_asof limits all retrospective market evidence. Entry references
and NAV have additional execution-time cutoffs. Monetary summaries are scoped
by currency. Attribution components overlap and have no additive total.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from statistics import mean, median
from typing import Any, Iterable, Mapping, Sequence

from smartmoney_cub_harness.episodes import EpisodeFill, PositionEpisode
from smartmoney_cub_harness.outcome_v2 import _benchmark_return, _calendar, _prices, _time, finite_number, validate_pit_row
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.stats import _quantile

MARKET_MISSING = "insufficient_market_data"
CENSORED = "right_censored"
NA = "not_applicable"


def _status(status: str = "ok", **values: Any) -> dict:
    return {"status": status, **values}


def _distribution(values: Iterable[float]) -> dict:
    ordered = sorted(values)
    keys = ("p05", "q1", "median", "q3", "p95")
    if not ordered:
        return {"n": 0, **dict.fromkeys((*keys, "iqr"))}
    quantiles = dict(zip(keys, (_quantile(ordered, p) for p in (.05, .25, .5, .75, .95))))
    return {"n": len(ordered), **quantiles, "iqr": quantiles["q3"] - quantiles["q1"]}


def _aware(moment: datetime | None) -> bool:
    return moment is not None and moment.utcoffset() is not None


def _positive(value: Any) -> bool:
    return finite_number(value) and value > 0


def _sign(episode: PositionEpisode) -> int:
    return 1 if episode.direction == "LONG" else -1


def _price_mark(row: dict, episode: PositionEpisode, asof: datetime, at: datetime) -> float | None:
    validate_pit_row(row, asof)
    if (_time(row["bar_end_at"]) != at or row["instrument_id"] != episode.instrument_id
            or row["market"] != episode.market or row["adjustment_basis"] != episode.adjustment_basis
            or row.get("currency") != episode.currency):
        return None
    price = row.get("price")
    return price if _positive(price) else None


def _picking(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None) -> dict:
    cost = sum(entry.amount + entry.fee for entry in episode.entry_fills)
    net_return = float(100 * episode.net_pnl / cost) if cost and episode.fees_known else None
    benchmark_return = None
    benchmark = evidence.get("benchmark")
    if (benchmark and cutoff and episode.currency and _aware(episode.entry_at) and _aware(episode.exit_at)):
        for mark in (benchmark.get("entry"), benchmark.get("exit")):
            if mark is not None:
                validate_pit_row(mark, cutoff)
        benchmark_return = _benchmark_return(
            benchmark, {"currency": episode.currency, "adjustment_basis": episode.adjustment_basis},
            episode.entry_at.isoformat(), episode.exit_at.isoformat(), cutoff,
        )
    return _status(
        MARKET_MISSING if benchmark_return is None else "insufficient_fees" if net_return is None else "ok",
        actual_net_pnl=float(episode.net_pnl) if episode.fees_known else None, actual_net_return_pct=net_return,
        booked_net_pnl=float(episode.net_pnl), fees_known=episode.fees_known,
        benchmark_return_pct=benchmark_return,
        net_excess_return_pct=(net_return - _sign(episode) * benchmark_return
                               if net_return is not None and benchmark_return is not None else None),
    )


def _entry_reference(entry: EpisodeFill, episode: PositionEpisode, reference: dict) -> float | None:
    if not _aware(entry.at) or not episode.currency:
        return None
    start = _time(reference.get("session_open_at"))
    end = _time(reference.get("session_close_at"))
    if not start <= entry.at <= end:
        return None
    row = reference["mark"]
    if row.get("session_id") != reference.get("session_id"):
        return None
    method = reference.get("method")
    if method == "session_open":
        return _price_mark(row, episode, entry.at, start)
    if method == "vwap":
        window_start = _time(reference.get("window_start_at"))
        window_end = _time(reference.get("window_end_at"))
        if not _time(reference.get("window_declared_at")) <= window_start:
            return None
        if not start <= window_start < window_end <= entry.at or _time(row["bar_start_at"]) != window_start:
            return None
        return _price_mark(row, episode, entry.at, window_end)
    return None


def _entry_timing(episode: PositionEpisode, evidence: Mapping) -> dict:
    if not episode.matches:
        return _status(CENSORED)
    quantities: defaultdict[int, Decimal] = defaultdict(Decimal)
    for match in episode.matches:
        quantities[match.entry_index] += match.quantity
    weighted_bps = 0.0
    support = Decimal(0)
    references = evidence.get("entry_references", {})
    for index, quantity in quantities.items():
        entry = episode.entry_fills[index]
        ref = references.get(entry.fill_id)
        price = _entry_reference(entry, episode, ref) if ref else None
        if price is not None:
            deviation = _sign(episode) * 10000 * (float(entry.price) / price - 1)
            weighted_bps += float(quantity) * deviation
            support += quantity
    matched = sum(quantities.values())
    return _status("ok" if support == matched else MARKET_MISSING,
                   bps=weighted_bps / float(matched) if support == matched else None,
                   matched_quantity=float(matched), reference_quantity=float(support))


def _initial_sizing(episode: PositionEpisode, evidence: Mapping) -> dict:
    first = episode.entry_fills[0]
    result = {"quantity": float(first.quantity), "amount": float(first.amount),
              "weight_pct": None, "equal_risk_weight_pct": None}
    snapshot = evidence.get("nav")
    if not snapshot or not _aware(first.at) or not episode.currency or not _positive(snapshot.get("nav")):
        return _status("insufficient_nav", **result)
    if (_time(snapshot.get("at")) > _time(snapshot.get("available_at"))
            or _time(snapshot.get("available_at")) >= first.at):
        raise ValueError("NAV snapshot must be available strictly before entry")
    if snapshot.get("account_id") != episode.account_id or snapshot.get("currency") != episode.currency:
        return _status("insufficient_nav", **result)
    holdings = snapshot.get("holdings_volatility_pct", {})
    if (snapshot.get("complete_holdings") is not True or not _positive(snapshot.get("entry_volatility_pct"))
            or not all(_positive(volatility) for volatility in holdings.values())):
        return _status("insufficient_risk_data", **result)
    volatility = snapshot["entry_volatility_pct"]
    # Inverse-volatility reference across the complete declared investment set.
    volatilities = {**holdings, episode.instrument_id: volatility}
    equal_weight = 100 / math.fsum(volatility / item for item in volatilities.values())
    return _status(quantity=result["quantity"], amount=result["amount"],
                   weight_pct=100 * float(first.amount) / snapshot["nav"],
                   equal_risk_weight_pct=equal_weight)


def _scaling_in(episode: PositionEpisode) -> dict:
    if not episode.scaling_in_count:
        return _status(NA)
    rows = []
    for index, entry in enumerate(episode.entry_fills[1:], 1):
        matches = [match for match in episode.matches if match.entry_index == index]
        net = float(sum(match.net_pnl for match in matches)) if matches else None
        rows.append({"fill_id": entry.fill_id, "matched_quantity": float(sum(match.quantity for match in matches)),
                     "incremental_net_pnl": net if episode.fees_known else None, "booked_net_pnl": net})
    status = "ok" if episode.fees_known else "insufficient_fees"
    if episode.status != "closed":
        status = CENSORED
    return _status(status, lots=rows)


def _size_adjusting(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None) -> dict:
    rows = []
    exits = episode.exit_fills[:-1] if episode.status == "closed" else episode.exit_fills
    for kind, fills in (("scaling_in", episode.entry_fills[1:]), ("scaling_out", exits)):
        for fill in fills:
            delta = _sign(episode) * (1 if kind == "scaling_in" else -1)
            rows.append({"fill_id": fill.fill_id, "at": fill.at.isoformat() if fill.at else None,
                         "trade_date": fill.trade_date,
                         "overlaps": kind, "signed_quantity_change": float(delta * fill.quantity),
                         "signed_notional_change": float(delta * fill.amount),
                         "booked_fee": float(fill.fee), "fee_basis": fill.fee_basis})
    for event in evidence.get("adjustment_events", ()):
        at = _time(event.get("at"))
        if (cutoff is None or not _aware(episode.entry_at)
                or not episode.entry_at < at <= _time(event.get("available_at")) <= cutoff
                or (episode.exit_at is not None and at >= episode.exit_at)):
            raise ValueError("adjustment event must be observed inside the holding interval")
        fee, exposure = event.get("fee", 0), event.get("signed_notional_change", 0)
        if event.get("kind") not in {"exposure_mark", "non_execution_fee"} or not all(
            finite_number(value) for value in (fee, exposure)
        ):
            raise ValueError("invalid adjustment event")
        rows.append({"at": at.isoformat(), "trade_date": at.date().isoformat(), "overlaps": None,
                     "event_kind": event["kind"], "signed_notional_change": exposure,
                     "reported_fee": fee, "fee_basis": "audit_only"})
    rows.sort(key=lambda row: row["at"] or row["trade_date"])
    return _status("ok" if rows else NA, exposure_events=rows)


def _scaling_out(episode: PositionEpisode) -> dict:
    if episode.status != "closed":
        return _status(CENSORED)
    if not episode.scaling_out_count:
        return _status(NA)
    final = episode.exit_fills[-1]
    lots = [{"fill_id": fill.fill_id,
             "price_contribution": float(_sign(episode) * fill.quantity
                                         * (fill.price * fill.multiplier - final.price * final.multiplier))}
            for fill in episode.exit_fills[:-1]]
    return _status(lots=lots, price_contribution=sum(lot["price_contribution"] for lot in lots))


def _marked_holding_path(
    episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None,
) -> tuple[list[tuple[float, float]], bool]:
    start, end = episode.entry_at, episode.exit_at
    fills = (*episode.entry_fills, *episode.exit_fills)
    if (not cutoff or not _aware(start) or not _aware(end) or end <= start
            or not all(_aware(fill.at) for fill in fills) or not episode.fees_known):
        return [], False
    rows = evidence.get("holding_path", ())
    # Strictly contiguous minute bars can resolve the observed minute-path peak.
    # Other rows contribute only if the entire interval is within one exposure state.
    marks = []
    intervals = []
    for row in sorted(rows, key=lambda row: _time(row.get("bar_start_at"))):
        validate_pit_row(row, cutoff)
        left, right = _time(row["bar_start_at"]), _time(row["bar_end_at"])
        if (row["instrument_id"] != episode.instrument_id or row["market"] != episode.market
                or row["adjustment_basis"] != episode.adjustment_basis or row.get("currency") != episode.currency
                or left < start or right > end or any(left < fill.at < right for fill in fills)):
            continue
        _, high, low, close = _prices(row)
        sign = _sign(episode)
        inventory = cash_flow = Decimal(0)
        for fill in episode.entry_fills:
            if fill.at <= left:
                inventory += sign * fill.quantity * fill.multiplier
                cash_flow -= sign * fill.amount + fill.fee
        for fill in episode.exit_fills:
            if fill.at <= left:
                inventory -= sign * fill.quantity * fill.multiplier
                cash_flow += sign * fill.amount - fill.fee
        extreme = high if sign == 1 else low
        marks.append((float(cash_flow + inventory * Decimal(str(extreme))),
                      float(cash_flow + inventory * Decimal(str(close)))))
        intervals.append((left, right))
    return marks, bool(marks) and _full_minute_path(start, end, intervals, evidence.get("market_calendar"))


def _mfe(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None) -> dict:
    marks, exact = _marked_holding_path(episode, evidence, cutoff)
    lower = max((extreme for extreme, _ in marks), default=None)
    return {"mfe_mode": "resolved_minute_path" if exact else "lower_bound" if marks else "unknown",
            "mfe_net_pnl": lower if exact else None, "mfe_lower_bound": lower}


def holding_drawdown_pct(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None) -> float | None:
    """Within-episode marked drawdown on complete minute closes, over entry cash committed."""
    marks, exact = _marked_holding_path(episode, evidence, cutoff)
    if not exact or episode.net_pnl is None:
        return None
    peak = drawdown = 0.0
    for value in [*(close for _, close in marks), float(episode.net_pnl)]:
        peak = max(peak, value)
        drawdown = max(drawdown, peak - value)
    basis = sum(fill.amount + fill.fee for fill in episode.entry_fills)
    return 100 * drawdown / float(basis) if basis > 0 else None


def _full_minute_path(start: datetime, end: datetime, intervals: Sequence[tuple[datetime, datetime]],
                      declared_calendar: dict | None) -> bool:
    if any(right - left > timedelta(minutes=1) for left, right in intervals):
        return False
    expected = [(start, end)]
    if declared_calendar is not None:
        sessions = _calendar(declared_calendar).values()
        expected = [(max(start, session.open_at), min(end, session.close_at))
                    for session in sessions if session.open_at < end and session.close_at > start]
    actual: list[tuple[datetime, datetime]] = []
    for left, right in intervals:
        if actual and actual[-1][1] == left:
            actual[-1] = (actual[-1][0], right)
        else:
            actual.append((left, right))
    return bool(expected) and expected[0][0] == start and expected[-1][1] == end and expected == actual


def _exit_timing(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None, window: timedelta) -> dict:
    if episode.status != "closed":
        return _status(CENSORED, realized_net_pnl=float(episode.net_pnl))
    mfe = _mfe(episode, evidence, cutoff)
    final = episode.exit_fills[-1]
    mark = evidence.get("post_exit_mark")
    target = float(final.price)
    price = None
    if mark and cutoff and _aware(final.at) and episode.currency:
        price = _price_mark(mark, episode, cutoff, final.at + window)
    peak = mfe["mfe_net_pnl"]
    return _status("ok" if price is not None and peak is not None else MARKET_MISSING,
                   realized_net_pnl=float(episode.net_pnl), post_window_seconds=window.total_seconds(),
                   post_window_return_pct=_sign(episode) * 100 * (price / target - 1) if price is not None else None,
                   capture_ratio=float(episode.net_pnl) / peak if peak is not None and peak > 0 else None,
                   **mfe)


CAPABILITIES = ("stock_picking", "entry_timing", "initial_sizing", "scaling_in",
                "size_adjusting", "scaling_out", "exit_timing")


def _attribution(episode: PositionEpisode, evidence: Mapping, cutoff: datetime | None, window: timedelta) -> dict:
    if episode.left_truncated or episode.corporate_action_flag:
        return dict.fromkeys(CAPABILITIES, _status("incomplete_lifecycle"))
    closed = episode.status == "closed"
    return {
        "stock_picking": _picking(episode, evidence, cutoff) if closed else _status(CENSORED),
        "entry_timing": _entry_timing(episode, evidence),
        "initial_sizing": _initial_sizing(episode, evidence),
        "scaling_in": _scaling_in(episode),
        "size_adjusting": _size_adjusting(episode, evidence, cutoff),
        "scaling_out": _scaling_out(episode),
        "exit_timing": _exit_timing(episode, evidence, cutoff, window),
    }


def _risk_summary(episodes: Sequence[PositionEpisode]) -> dict:
    mature = [item for item in episodes if item.fees_known]
    pnl = sorted(float(item.net_pnl) for item in mature)
    # Lower-tail mean with a fractional boundary observation at exactly 5%.
    tail = None
    if len(pnl) >= 50:
        size = len(pnl) * .05
        whole = int(size)
        tail = (math.fsum(pnl[:whole]) + (size - whole) * pnl[whole]) / size
    return {
        "net_expectancy": mean(pnl) if pnl else None, "net_pnl_quantiles": _distribution(pnl),
        "fee_quantiles": _distribution(float(item.total_fees) for item in mature),
        "holding_seconds": _distribution(item.holding_seconds for item in episodes if item.holding_seconds is not None),
        "holding_days": _distribution(item.holding_days for item in episodes if item.holding_days is not None),
        "closed_episodes": len(episodes), "mature_samples": len(mature),
        "fee_coverage": len(mature) / len(episodes) if episodes else None,
        "cvar_95": tail, "cvar_95_status": "ok" if tail is not None else "low_support",
    }


def _disposition(episodes: Sequence[PositionEpisode], risk_set: Sequence[Mapping] | None,
                 all_episodes: Mapping[str, PositionEpisode], cutoff: datetime | None) -> dict:
    groups = {}
    for unit in ("holding_seconds", "holding_days"):
        winners = _distribution(getattr(item, unit) for item in episodes
                                if item.net_pnl > 0 and getattr(item, unit) is not None)
        losers = _distribution(getattr(item, unit) for item in episodes
                               if item.net_pnl < 0 and getattr(item, unit) is not None)
        groups[unit] = {"winners": winners, "losers": losers,
                        "median_delta": winners["median"] - losers["median"] if winners["n"] and losers["n"] else None,
                        "iqr_delta": winners["iqr"] - losers["iqr"] if winners["n"] and losers["n"] else None}
    if risk_set is None:
        return {"mode": "closed_descriptive_only", **groups}
    totals = Counter()
    survival = {"gain": 1.0, "loss": 1.0}
    counts: defaultdict[datetime, Counter] = defaultdict(Counter)
    opportunity_sets: defaultdict[tuple[str, datetime], set[str]] = defaultdict(set)
    seen = set()
    for row in risk_set:
        moment = _time(row.get("at"))
        if cutoff is None or not moment <= _time(row.get("available_at")) <= cutoff:
            raise ValueError("risk-set rows require observed PIT marks")
        episode = all_episodes.get(row.get("episode_id"))
        if (episode is None or not _aware(episode.entry_at) or moment <= episode.entry_at
                or (episode.exit_at is not None and moment > episode.exit_at)
                or (episode.episode_id, moment) in seen):
            raise ValueError("invalid or duplicate risk-set exposure")
        seen.add((episode.episode_id, moment))
        opportunity_sets[episode.account_id, moment].add(episode.episode_id)
        pnl = row.get("marked_net_pnl")
        if not finite_number(pnl) or type(row.get("realized")) is not bool:
            raise ValueError("invalid marked net PnL or realization flag")
        realized = row["realized"]
        if realized and not any(fill.at == moment for fill in episode.exit_fills):
            raise ValueError("realization must match an actual exit fill")
        state = "gain" if pnl > 0 else "loss" if pnl < 0 else "flat"
        counts[moment][state] += 1
        counts[moment][state + "_realized"] += int(realized)
    for (account, moment), ids in opportunity_sets.items():
        expected = {item.episode_id for item in all_episodes.values()
                    if item.account_id == account and _aware(item.entry_at)
                    and item.entry_at < moment and (item.exit_at is None or moment <= item.exit_at)}
        if ids != expected:
            raise ValueError("risk-set snapshot omits observed open exposures")
    for moment in sorted(counts):
        sample = counts[moment]
        totals.update(sample)
        for state in survival:
            if sample[state]:
                survival[state] *= 1 - sample[state + "_realized"] / sample[state]
    return {"mode": "marked_risk_set", **groups, "risk_set_counts": dict(totals),
            "pgr": totals["gain_realized"] / totals["gain"] if totals["gain"] else None,
            "plr": totals["loss_realized"] / totals["loss"] if totals["loss"] else None,
            "risk_set_survival_ratio": survival["gain"] / survival["loss"]
            if totals["gain"] and totals["loss"] and survival["loss"] else None}


def _post_loss(episodes: Sequence[PositionEpisode], mature: Sequence[PositionEpisode]) -> dict:
    entries: defaultdict[str, list[PositionEpisode]] = defaultdict(list)
    for item in episodes:
        if _aware(item.entry_at):
            entries[item.account_id].append(item)
    closures: defaultdict[str, list[PositionEpisode]] = defaultdict(list)
    for item in episodes:
        if _aware(item.exit_at):
            closures[item.account_id].append(item)
    mature_ids = {item.episode_id for item in mature}
    observations = []
    for account, openings in entries.items():
        previous_at = None
        for at in sorted({item.entry_at for item in openings}):
            next_entries = [item for item in openings if item.entry_at == at]
            intervening = [item for item in closures[account] if item.exit_at < at
                           and (previous_at is None or previous_at <= item.exit_at)]
            previous_at = at
            if len(next_entries) != 1 or not intervening:
                continue
            latest = max(item.exit_at for item in intervening)
            realized = [item for item in intervening if item.exit_at == latest]
            if len(realized) != 1:
                continue
            loss, entry = realized[0], next_entries[0]
            if (loss.episode_id not in mature_ids or loss.net_pnl >= 0 or not entry.currency
                    or entry.currency != loss.currency or entry.left_truncated or entry.corporate_action_flag):
                continue
            history = [float(item.entry_fills[0].amount) for item in mature
                       if item.account_id == account and item.currency == loss.currency
                       and _aware(item.exit_at) and item.exit_at < latest]
            if history:
                observations.append(float(entry.entry_fills[0].amount) / median(history) - 1)
    return _distribution(observations)


def _bursts(episodes: Sequence[PositionEpisode], window: timedelta) -> dict:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    counts: defaultdict[str, Counter] = defaultdict(Counter)
    for item in episodes:
        if _aware(item.entry_at) and not item.left_truncated:
            counts[item.account_id][(item.entry_at - epoch) // window] += 1
    return {"window_seconds": window.total_seconds(), "anchor": epoch.isoformat(),
            "by_account": {account: {"observed_windows": len(counter), "peak_entries": max(counter.values()),
                                     "windows_with_multiple_entries": sum(count > 1 for count in counter.values()),
                                     "windows": [{"starts_at": (epoch + index * window).isoformat(), "entries": count}
                                                 for index, count in sorted(counter.items())]}
                           for account, counter in counts.items()}}


def analyze_decision_quality(
    episodes: Iterable[PositionEpisode], *, evidence: Mapping[str, Mapping] | None = None,
    observation_asof: datetime | str | None = None, risk_set: Sequence[Mapping] | None = None,
    post_exit_window: timedelta = timedelta(days=1), burst_window: timedelta = timedelta(days=1),
) -> dict:
    """Return capability results, disjoint support counts and descriptive associations.

    Risk-set rows represent complete, explicitly supplied marked opportunities
    at each evaluation time. A realized row must coincide with a journal exit.
    The survival ratio is the gain-state versus loss-state product of discrete
    opportunity survival factors, with each observation's current marked state.
    """
    if min(post_exit_window, burst_window) <= timedelta():
        raise ValueError("windows must be positive")
    cutoff = _time(observation_asof) if isinstance(observation_asof, str) else observation_asof
    if cutoff is not None and not _aware(cutoff):
        raise ValueError("observation_asof must be timezone-aware")
    episodes = tuple(episodes)
    by_id = {item.episode_id: item for item in episodes}
    if len(by_id) != len(episodes):
        raise ValueError("episode IDs must be unique")
    if cutoff is not None and any(fill.at > cutoff for item in episodes
                                  for fill in (*item.entry_fills, *item.exit_fills) if _aware(fill.at)):
        raise ValueError("fill is later than observation_asof")
    rows = {item.episode_id: _attribution(item, (evidence or {}).get(item.episode_id, {}), cutoff, post_exit_window)
            for item in episodes}
    support = {}
    for capability in CAPABILITIES:
        statuses = Counter(item[capability]["status"] for item in rows.values())
        mature = statuses["ok"]
        missing = sum(count for status, count in statuses.items() if status not in ("ok", NA, CENSORED))
        support[capability] = {"eligible_episodes": mature + missing, "mature_samples": mature,
                               "data_missing": missing, "not_applicable": statuses[NA], "right_censored": statuses[CENSORED]}
    closed: defaultdict[str, list[PositionEpisode]] = defaultdict(list)
    for item in episodes:
        if item.status == "closed" and not (item.left_truncated or item.corporate_action_flag):
            closed[item.currency].append(item)
    mature_episodes = [item for group in closed.values() for item in group if item.fees_known]
    known_mfe = [(item, rows[item.episode_id]["exit_timing"]["mfe_net_pnl"])
                 for item in mature_episodes if rows[item.episode_id]["exit_timing"].get("mfe_net_pnl") is not None]
    giveback = [item.net_pnl < 0 for item, peak in known_mfe if peak > 0]
    return {
        "schema": "smartmoney_cub_decision_quality.v1", "safety": SAFETY_DECLARATION,
        "episodes": rows, "capability_matrix": support,
        "realized_by_currency": {currency: _risk_summary(group) for currency, group in closed.items()},
        "behavior": {
            "interpretation": "descriptive_association",
            "disposition_effect": _disposition(mature_episodes, risk_set, by_id, cutoff),
            "post_loss_sizing_tilt": _post_loss(episodes, mature_episodes),
            "overtrading_burst": _bursts(episodes, burst_window),
            "profit_giveback": {"mature_samples": len(giveback),
                                "data_missing": len(mature_episodes) - len(known_mfe),
                                "not_applicable": len(known_mfe) - len(giveback),
                                "rate": sum(giveback) / len(giveback) if giveback else None},
        },
    }
