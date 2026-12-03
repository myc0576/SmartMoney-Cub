"""Offline, budgeted DSL evolution over a frozen Dev walk-forward clock."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
import hashlib
import json
import math
from pathlib import Path
from random import Random
import sqlite3
import time
from typing import Any, Iterable, Mapping
from uuid import uuid4

from smartmoney_cub_harness import stats
from smartmoney_cub_harness.outcome_v2 import PIT_FIELDS
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.trader.backtest import dsl_v2, engine_v2
from smartmoney_cub_harness.trader.backtest.dsl import StrategyError
from smartmoney_cub_harness.trader.backtest.engine import _PendingOrder

EVALUATOR_VERSION = "rsi.walk_forward.v1"
COST_MODEL_VERSION = "backtest.dual_bps.v1"
_STATUSES = ("no_signal", "rejected", "unfilled", "right_censored", "completed")
_PARTITION_FIELDS = ("partition", "split_role", "dataset_role", "split", "role")
_BAR_FIELDS = PIT_FIELDS | {
    "open", "high", "low", "close", "volume", "first_sellable_at", "entry_tradable", "exit_tradable",
}


class ImmutableFieldViolation(ValueError):
    """The proposed edit falls outside the frozen search space."""


class HoldoutLeakageError(ValueError):
    """Only explicit Dev and Val slices can enter the search."""


class RunContractError(ValueError):
    """The persisted run contract cannot be resumed as requested."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RsiDataSlice:
    split_id: str
    partition: str
    _rows_json: str = field(repr=False)

    @classmethod
    def from_rows(cls, split_id: str, partition: str, rows: Iterable[Mapping]) -> RsiDataSlice:
        _check_partition(partition)
        frozen_rows = []
        for row in rows:
            _check_row_partition(row, partition)
            # Nonfinite numeric input is represented as invalid/missing and
            # fails PIT validation without ever entering a JSON artifact.
            frozen_rows.append({
                key: None if type(row[key]) is float and not math.isfinite(row[key]) else row[key]
                for key in _BAR_FIELDS if key in row
            })
        return cls(split_id, partition, _json(frozen_rows))

    def __post_init__(self) -> None:
        _check_partition(self.partition)
        if not isinstance(self.split_id, str) or not self.split_id.strip():
            raise ValueError("split_id is required")
        rows = json.loads(self._rows_json)
        if not isinstance(rows, list):
            raise ValueError("a data slice requires a list of bars")
        for row in rows:
            _check_row_partition(row, self.partition)
            if row.keys() - _BAR_FIELDS:
                raise ValueError("RsiDataSlice.from_rows owns bar normalization")
        object.__setattr__(self, "_rows_json", _json(rows))

    @property
    def rows(self) -> list[dict]:
        return json.loads(self._rows_json)


def _check_partition(partition: str) -> None:
    if partition not in ("dev", "val"):
        raise HoldoutLeakageError("search accepts only explicit dev or val partitions")


def _check_row_partition(row: Mapping, partition: str) -> None:
    for key in _PARTITION_FIELDS:
        if key in row and row[key] != partition:
            raise HoldoutLeakageError("row partition differs from its dev or val slice")


def _require_slice(data: RsiDataSlice) -> None:
    _check_partition(getattr(data, "partition", None))
    if not isinstance(data, RsiDataSlice):
        raise TypeError("search requires an RsiDataSlice")


@dataclass(frozen=True)
class ParameterEdit:
    path: tuple[str | int, ...]
    value: int | float


@dataclass(frozen=True)
class RsiCandidateNode:
    canonical_dsl: str
    parent_hash: str | None = None
    generation: int = 0
    mutation_summary: str = "seed"
    derived_patch_ops: tuple[ParameterEdit, ...] = ()
    candidate_hash: str = field(init=False)

    def __post_init__(self) -> None:
        canonical = _json(dsl_v2.load_strategy_v2(self.canonical_dsl).to_dict())
        _check_risk_and_bounds(json.loads(canonical))
        if type(self.generation) is not int or self.generation < 0:
            raise ValueError("generation must be a nonnegative integer")
        if (self.parent_hash is None) != (self.generation == 0):
            raise ValueError("only a root candidate may omit the parent hash")
        object.__setattr__(self, "canonical_dsl", canonical)
        object.__setattr__(self, "candidate_hash", _digest(canonical))
        edits = tuple(self.derived_patch_ops)
        if any(not isinstance(edit, ParameterEdit) or not isinstance(edit.path, tuple)
               or any(type(part) not in (str, int) for part in edit.path)
               or not stats._finite(edit.value) for edit in edits):
            raise ValueError("lineage patches must contain immutable numeric replacement records")
        object.__setattr__(self, "derived_patch_ops", edits)

    @classmethod
    def from_strategy(cls, strategy: Mapping) -> RsiCandidateNode:
        return cls(_json(dsl_v2.validate_strategy_v2(strategy).to_dict()))

    @property
    def strategy(self) -> dict:
        return json.loads(self.canonical_dsl)

    @property
    def structure_fingerprint(self) -> str:
        payload = self.strategy
        del payload["name"]
        for path, (_, _, step) in _mutable_fields(payload).items():
            container, key = _at_path(payload, path)
            container[key] = round(container[key] / step)
        for side in ("entry", "exit"):
            payload[side]["all"].sort(key=_json)
        return _digest(_json(payload))


def _mutable_fields(payload: dict) -> dict[tuple, tuple[float, float, float]]:
    """Existing numeric leaves only, with frozen bounds and fingerprint bins."""
    fields = {
        ("indicators", index, "period"): (2 if indicator["kind"] == "rsi" else 1, 250, 1)
        for index, indicator in enumerate(payload["indicators"])
    }
    rsi_ids = {item["id"] for item in payload["indicators"] if item["kind"] == "rsi"}
    for side in ("entry", "exit"):
        for index, condition in enumerate(payload[side]["all"]):
            operator, operands = next(iter(condition.items()))
            is_rsi = any(isinstance(item, str) and item in rsi_ids for item in operands)
            for position, operand in enumerate(operands):
                if isinstance(operand, dict) and operand["kind"] == "constant":
                    path = (side, "all", index, operator, position, "value")
                    fields[path] = (0, 100, 0.5) if is_rsi else (-1e6, 1e6, 0.5)
    fields["stop", "value"] = (0.5, 25, 0.25) if payload["stop"]["kind"] == "percent" else (0.25, 8, 0.25)
    target = payload["target"]["kind"]
    if target != "none":
        fields["target", "value"] = (0.5, 50, 0.25) if target == "percent" else (0.25, 10, 0.25)
    if payload["sizing"]["kind"] != "fixed_quantity":
        fields["sizing", "value"] = (0.001, 1, 0.001)
    return fields


def _at_path(payload: dict, path: tuple) -> tuple[Any, str | int]:
    for part in path[:-1]:
        payload = payload[part]
    return payload, path[-1]


def _check_risk_and_bounds(payload: dict) -> None:
    if (payload["stop"]["kind"] == "none" or payload["safety"] != SAFETY_DECLARATION
            or payload["execution"] != {"fill": "next_open"}):
        raise ImmutableFieldViolation("risk and execution contract is required")
    for path, (low, high, _) in _mutable_fields(payload).items():
        container, key = _at_path(payload, path)
        if not stats._finite(container[key]) or not low <= container[key] <= high:
            raise ImmutableFieldViolation(f"parameter outside frozen bounds: {path!r}")
    # Reject conjunctive bands narrower than one threshold bin.
    for side in ("entry", "exit"):
        bands: dict[str, tuple[float, float]] = {}
        for condition in payload[side]["all"]:
            operator, operands = next(iter(condition.items()))
            if operator not in ("gt", "gte", "lt", "lte"):
                continue
            left, right = operands
            if isinstance(left, dict):
                left, right = right, left
                operator = {"gt": "lt", "gte": "lte", "lt": "gt", "lte": "gte"}[operator]
            if not isinstance(left, str) or not isinstance(right, dict):
                continue
            lo, hi = bands.get(left, (-math.inf, math.inf))
            value = right["value"]
            bands[left] = (max(lo, value), hi) if operator in ("gt", "gte") else (lo, min(hi, value))
        if any(hi - lo < 0.5 for lo, hi in bands.values()):
            raise ImmutableFieldViolation("threshold band is narrower than the frozen search resolution")


def mutate_candidate(parent: RsiCandidateNode, edits: Iterable[ParameterEdit]) -> RsiCandidateNode:
    """Rebuild the complete DSL from the parent's immutable canonical snapshot."""
    edits = tuple(edits)
    payload = parent.strategy
    allowed = _mutable_fields(payload)
    seen = set()
    for edit in edits:
        path = edit.path
        if (not isinstance(path, tuple) or any(type(part) not in (str, int) for part in path)
                or path not in allowed or path in seen):
            raise ImmutableFieldViolation("only distinct whitelisted numeric paths may be replaced")
        seen.add(path)
        low, high, _ = allowed[path]
        value = edit.value
        if (not stats._finite(value) or not low <= value <= high
                or (path[-1] == "period" and type(value) is not int)):
            raise ImmutableFieldViolation(f"invalid parameter replacement: {path!r}")
        container, key = _at_path(payload, path)
        container[key] = value
    try:
        return RsiCandidateNode(_json(payload), parent.candidate_hash, parent.generation + 1,
                                "bounded parameter replacement", edits)
    except StrategyError as exc:
        raise ImmutableFieldViolation("canonical DSL failed secondary validation") from exc


@dataclass(frozen=True)
class RsiThresholds:
    min_signal_count: int = 20
    min_coverage: float = 0.05
    min_active_blocks: int = 5
    max_open_exposure_count: int = 2
    max_right_censored_rate: float = 0.10
    max_unfilled_or_censored_rate: float = 0.20
    max_holding_bars: int = 10
    walk_forward_folds: int = 5
    embargo_seconds: int = 0
    n_resamples: int = 1000
    stagnation_rounds: int = 20
    min_improvement: float = 0.0
    max_violation_rate: float = 0.25

    def __post_init__(self) -> None:
        minima = {
            "min_signal_count": 1, "min_active_blocks": 5, "max_open_exposure_count": 0,
            "max_holding_bars": 1, "walk_forward_folds": 2, "embargo_seconds": 0,
            "n_resamples": 1, "stagnation_rounds": 1,
        }
        for name, minimum in minima.items():
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"invalid {name}")
        for value in (self.min_coverage, self.max_right_censored_rate,
                      self.max_unfilled_or_censored_rate, self.max_violation_rate):
            if not stats._finite(value) or not 0 <= value <= 1:
                raise ValueError("rates must be finite and in [0, 1]")
        if self.min_coverage == 0 or not stats._finite(self.min_improvement) or self.min_improvement < 0:
            raise ValueError("expected positive coverage and nonnegative finite improvement")


@dataclass(frozen=True)
class RsiCostModel:
    initial_cash: float = 100_000.0
    fees_bps: float = 0.0
    slippage_bps: float = 0.0

    def __post_init__(self) -> None:
        if (not all(stats._finite(value) for value in asdict(self).values()) or self.initial_cash <= 0
                or not 0 <= self.fees_bps < 10000 or not 0 <= self.slippage_bps < 10000):
            raise ValueError("invalid offline cost model")


@dataclass(frozen=True)
class Opportunity:
    market: str
    instrument_id: str
    decision_time: str
    bar_start_at: str
    block_id: int
    source: str
    quality: str


@dataclass(frozen=True)
class OpportunityOutcome:
    status: str
    net_contribution_pct: float | None = None

    def __post_init__(self) -> None:
        if self.status not in _STATUSES:
            raise ValueError("unknown opportunity status")
        has_value = self.net_contribution_pct is not None
        if has_value != (self.status == "completed") or (has_value and not stats._finite(self.net_contribution_pct)):
            raise ValueError("only completed outcomes carry finite net contributions")


@dataclass(frozen=True)
class OpportunitySetLedger:
    opportunities: tuple[Opportunity, ...]
    challenger: tuple[OpportunityOutcome, ...]
    baseline: tuple[OpportunityOutcome, ...]
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def __post_init__(self) -> None:
        for name in ("opportunities", "challenger", "baseline"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        keys = {(item.market, item.instrument_id, item.bar_start_at) for item in self.opportunities}
        if not len(keys) == len(self.opportunities) == len(self.challenger) == len(self.baseline):
            raise ValueError("paired outcomes must match the unique frozen opportunity clock")

    def compare(self, *, seed: int, n_resamples: int) -> dict:
        # Incomplete legs contribute zero realized P&L but stay in the clock denominator.
        # Coverage and execution gates decide whether that realized comparison is usable.
        return stats.paired_block_bootstrap_diff(
            [item.net_contribution_pct or 0.0 for item in self.challenger],
            [item.net_contribution_pct or 0.0 for item in self.baseline],
            [item.block_id for item in self.opportunities], seed=seed, n_resamples=n_resamples,
        )


class _WalkForwardEngine(engine_v2._EngineV2):
    """Add opportunity tracing and a fixed holding cap to the v2 simulator."""

    def __init__(self, spec, bars, costs, *, start, max_holding_bars, check_deadline):
        super().__init__(spec, bars, costs.initial_cash, costs.fees_bps, costs.slippage_bps)
        self.start = start
        self.holding_cap = max_holding_bars
        self.check_deadline = check_deadline
        self.outcomes: dict[int, OpportunityOutcome] = {}
        self.expired: set[int] = set()

    def _signal(self, index, bar):
        self.check_deadline()
        if index < self.start:
            return
        if self.position is not None and index - self.position.entry_index >= self.holding_cap - 1:
            if self.pending is None and self.position.latched_reason is None:
                self.pending = _PendingOrder("exit", index)
            return
        active = self.position is None and self.pending is None and index >= self.min_bars
        if active and dsl_v2.rule_holds_v2(self.rules.entry, self.series, index):
            super()._signal(index, bar)
            status = "unfilled" if self.pending is not None else "rejected"
            self.outcomes[index] = OpportunityOutcome(status)
        elif not active:
            super()._signal(index, bar)

    def _open_v2(self, order, index, bar):
        super()._open_v2(order, index, bar)
        if self.position is None:
            self.outcomes[order.signal_index] = OpportunityOutcome("rejected")

    def _fill_pending(self, index, bar):
        position = self.position
        if position is not None and index - position.entry_index >= self.holding_cap:
            if index - position.entry_index > self.holding_cap or not self._sellable(bar):
                self.expired.add(position.signal_index)
            elif position.latched_reason is None:
                self._close_position(index, bar.open, bar.open_time, reason="time_stop")
                return
        super()._fill_pending(index, bar)

    def run_opportunities(self) -> tuple[tuple[OpportunityOutcome, ...], int]:
        result = self.run()
        # Reject numeric overflow anywhere in the economic output.
        _json((result.trades, result.open_positions, result.equity_curve))
        for trade in result.trades:
            contribution = trade["net_pnl"] / self.initial_cash * 100
            self.outcomes[trade["signal_index"]] = OpportunityOutcome("completed", contribution)
        for position in result.open_positions:
            self.outcomes[position["signal_index"]] = OpportunityOutcome("right_censored")
        return (
            tuple(self.outcomes.get(index, OpportunityOutcome("no_signal"))
                  for index in range(self.start, len(self.bars))),
            len(self.expired),
        )


def _blocked(*codes: str, **details: Any) -> dict:
    return {"status": "blocked", "score": None, "blocker_codes": list(codes),
            "safety": SAFETY_DECLARATION, **details}


def _metrics(ledger: OpportunitySetLedger, outcomes: tuple[OpportunityOutcome, ...], expired: int) -> dict:
    counts = dict.fromkeys(_STATUSES, 0)
    completed_blocks = set()
    for opportunity, outcome in zip(ledger.opportunities, outcomes):
        counts[outcome.status] += 1
        if outcome.status == "completed":
            completed_blocks.add(opportunity.block_id)
    signals = len(outcomes) - counts["no_signal"]
    attempts = signals - counts["rejected"]
    censored = counts["right_censored"]
    return {
        "status_counts": counts, "signal_count": signals,
        "coverage": counts["completed"] / max(1, len(outcomes)),
        "active_blocks": len(completed_blocks), "open_exposure_count": censored,
        "expired_exposure_count": expired, "right_censored_rate": censored / max(1, attempts),
        "unfilled_or_censored_rate": (counts["unfilled"] + censored) / max(1, attempts),
        "rejected_or_unresolved_rate": (signals - counts["completed"]) / max(1, signals),
    }


def _exposure_blockers(metrics: dict, thresholds: RsiThresholds) -> list[str]:
    blockers = []
    if (metrics["open_exposure_count"] > thresholds.max_open_exposure_count
            or metrics["right_censored_rate"] > thresholds.max_right_censored_rate):
        blockers.append("open_exposure_limit")
    if metrics["expired_exposure_count"]:
        blockers.append("holding_limit")
    if metrics["unfilled_or_censored_rate"] > thresholds.max_unfilled_or_censored_rate:
        blockers.append("unfilled_or_censored_limit")
    if (metrics["status_counts"]["rejected"]
            and metrics["rejected_or_unresolved_rate"] > thresholds.max_unfilled_or_censored_rate):
        blockers.append("rejected_opportunity_limit")
    return blockers


def evaluate_candidate(
    challenger: RsiCandidateNode, baseline: RsiCandidateNode, data: RsiDataSlice, *,
    thresholds: RsiThresholds = RsiThresholds(), costs: RsiCostModel = RsiCostModel(),
    rng_seed: int = 42, deadline_monotonic_s: float | None = None,
    seen_fingerprints: Iterable[str] = (),
) -> dict:
    """Run the two validation stages and return a finite, JSON-ready verdict."""
    _require_slice(data)

    def check_deadline() -> None:
        if deadline_monotonic_s is not None and time.monotonic() >= deadline_monotonic_s:
            raise TimeoutError

    try:
        if deadline_monotonic_s is not None and not stats._finite(deadline_monotonic_s):
            return _blocked("invalid_deadline")
        check_deadline()
        specs = tuple(dsl_v2.validate_strategy_v2(node.strategy) for node in (challenger, baseline))
        for spec in specs:
            _check_risk_and_bounds(spec.to_dict())
        if specs[0].base.universe != specs[1].base.universe:
            return _blocked("opportunity_clock_mismatch")
        if challenger.structure_fingerprint in seen_fingerprints:
            return _blocked("duplicate_fingerprint")
    except TimeoutError:
        return _blocked("evaluation_timeout")
    except (StrategyError, ImmutableFieldViolation):
        return _blocked("risk_or_dsl_violation")
    except Exception:
        return _blocked("stage1_error")

    try:
        rows = data.rows
        bars = engine_v2._bars(rows, specs[0].base.universe.symbol)
        if len(bars) < thresholds.walk_forward_folds + 1:
            return _blocked("insufficient_time_blocks")
        # Reserve the first block for history. Each scored block runs from cash
        # with the same past indicator warm-up, and is cut at its own end.
        clocks = [bar.available for bar in bars]
        embargo = timedelta(seconds=thresholds.embargo_seconds)
        # Use actual observation time for labels and retain an exit horizon for
        # purging. The shared horizon is independent of both strategies' fills.
        maturity = [clocks[min(i + 1 + thresholds.max_holding_bars, len(bars) - 1)]
                    for i in range(len(bars))]
        windows = [{"decision_asof": clock, "label_available_at": label}
                   for clock, label in zip(clocks, maturity)]
        paired_outcomes: tuple[list[OpportunityOutcome], list[OpportunityOutcome]] = ([], [])
        expired = [0, 0]
        opportunities = []
        for block, (train, test) in enumerate(stats.purged_embargoed_splits(
                windows, n_splits=thresholds.walk_forward_folds + 1, embargo=embargo)):
            check_deadline()
            test_start = clocks[test[0]]
            if not any(maturity[index] + embargo < test_start for index in train):
                continue
            end = test[-1] + 1
            # Fixed DSL parameters need no fitting. Warm-up bars are point-in-time
            # inputs only and never start positions or contribute scored outcomes.
            for side, spec in enumerate(specs):
                simulator = _WalkForwardEngine(spec, bars[:end], costs, start=test[0],
                                               max_holding_bars=thresholds.max_holding_bars,
                                               check_deadline=check_deadline)
                outcomes, overdue = simulator.run_opportunities()
                paired_outcomes[side].extend(outcomes)
                expired[side] += overdue
            for index in test:
                row, bar = rows[index], bars[index]
                opportunities.append(Opportunity(bar.market, row["instrument_id"], bar.available.isoformat(),
                                                 bar.opened.isoformat(), block, row["source"], row["quality"]))
        ledger = OpportunitySetLedger(tuple(opportunities), *map(tuple, paired_outcomes))
        comparison = ledger.compare(seed=rng_seed, n_resamples=thresholds.n_resamples)
        check_deadline()
        metrics = _metrics(ledger, ledger.challenger, expired[0])
        baseline_metrics = _metrics(ledger, ledger.baseline, expired[1])
        details = {"comparison": comparison, "metrics": metrics, "baseline_metrics": baseline_metrics,
                   "opportunity_set": asdict(ledger)}
        blockers = _exposure_blockers(metrics, thresholds)
        blockers.extend(f"baseline_{code}" for code in _exposure_blockers(baseline_metrics, thresholds))
        if metrics["signal_count"] < thresholds.min_signal_count or metrics["coverage"] < thresholds.min_coverage:
            blockers.append("insufficient_coverage")
        if blockers:
            verdict = _blocked(*blockers, **details)
        elif comparison["status"] == "inconclusive" or metrics["active_blocks"] < thresholds.min_active_blocks:
            verdict = {"status": "inconclusive", "score": None, "blocker_codes": ["insufficient_time_blocks"],
                       "safety": SAFETY_DECLARATION, **details}
        else:
            verdict = {"status": "ok", "score": comparison["ci_lower"], "blocker_codes": [],
                       "safety": SAFETY_DECLARATION, **details}
        _json(verdict)
        check_deadline()
        return verdict
    except TimeoutError:
        return _blocked("evaluation_timeout")
    except (ArithmeticError, ValueError):
        return _blocked("invalid_evaluation_data")
    except Exception:
        return _blocked("stage2_error")


@dataclass(frozen=True)
class RsiRunPlan:
    split_id: str
    seed_candidate_hash: str
    parent_hash: str | None
    rng_seed: int
    max_evaluations: int
    deadline_monotonic_s: float
    evaluator_version: str = EVALUATOR_VERSION
    cost_model_version: str = COST_MODEL_VERSION
    thresholds: RsiThresholds = field(default_factory=RsiThresholds)
    costs: RsiCostModel = field(default_factory=RsiCostModel)
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.split_id, str) or not self.split_id.strip():
            raise ValueError("split_id is required")
        if (type(self.rng_seed) is not int or type(self.max_evaluations) is not int
                or self.max_evaluations < 1):
            raise ValueError("an integer seed and positive evaluation budget are required")
        if not stats._finite(self.deadline_monotonic_s) or self.deadline_monotonic_s < 0:
            raise ValueError("a finite monotonic deadline is required")
        if self.evaluator_version != EVALUATOR_VERSION or self.cost_model_version != COST_MODEL_VERSION:
            raise RunContractError("unsupported evaluator or cost model version")


@dataclass(frozen=True)
class RsiRunState:
    run_id: str
    plan: RsiRunPlan
    remaining_budget: int
    trials: tuple[dict, ...]
    stagnation_count: int
    violation_count: int
    stop_reason: str | None
    best_candidate_hash: str | None
    handoff_summary: dict
    safety: str = field(default=SAFETY_DECLARATION, init=False)

    def children_count(self, parent_hash: str) -> int:
        """Project distinct accepted lineage edges from the trial events."""
        return len({
            trial["candidate"]["candidate_hash"] for trial in self.trials
            if trial["candidate"] is not None and trial["candidate"]["parent_hash"] == parent_hash
            and trial["candidate"]["candidate_hash"] != parent_hash
            and trial["result"] is not None and "duplicate_fingerprint" not in trial["result"]["blocker_codes"]
        })


def _contract(plan: RsiRunPlan, seed: RsiCandidateNode, baseline: RsiCandidateNode, data: RsiDataSlice) -> str:
    _require_slice(data)
    if (data.split_id != plan.split_id or seed.candidate_hash != plan.seed_candidate_hash
            or seed.parent_hash != plan.parent_hash):
        raise RunContractError("split or seed lineage differs from the plan")
    if data.partition != "dev":
        raise RunContractError("evolution uses Dev data; Val is available for fixed-candidate evaluation")
    return _json({
        "plan": asdict(plan), "seed": asdict(seed), "baseline": asdict(baseline),
        "partition": data.partition, "data_digest": _digest(data._rows_json),
    })


@contextmanager
def _run_store(path: str | Path, *, create: bool):
    path = Path(path).resolve()
    if not create and not path.is_file():
        raise RunContractError("run does not exist")
    # A separate SQLite writer lock serializes resumes while the journal can
    # durably reserve work before evaluation. SQLite releases it on process exit.
    guard_path = path.with_name(path.name + ".guard")
    with closing(sqlite3.connect(guard_path, timeout=0)) as guard:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if str(exc) == "database is locked":
                raise RunContractError("run already has an active writer") from exc
            raise
        with closing(sqlite3.connect(path, isolation_level=None)) as store:
            yield store


def start_rsi_run(
    path: str | Path, plan: RsiRunPlan, seed: RsiCandidateNode, baseline: RsiCandidateNode, data: RsiDataSlice,
) -> RsiRunState:
    """Create a run once at its caller-owned journal path."""
    contract = _contract(plan, seed, baseline, data)
    with _run_store(path, create=True) as store:
        store.execute("BEGIN IMMEDIATE")
        store.execute("CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK (id = 1), "
                      "run_id TEXT NOT NULL, contract TEXT NOT NULL, wall_deadline REAL NOT NULL, stop_reason TEXT)")
        store.execute("CREATE TABLE IF NOT EXISTS trials (number INTEGER PRIMARY KEY, "
                      "proposal TEXT NOT NULL, result TEXT)")
        wall_deadline = time.time() + max(0, plan.deadline_monotonic_s - time.monotonic())
        if not math.isfinite(wall_deadline):
            raise RunContractError("deadline exceeds supported range")
        run_id = _digest(_json([uuid4().hex, contract]))
        try:
            store.execute("INSERT INTO run VALUES (1, ?, ?, ?, NULL)", (run_id, contract, wall_deadline))
        except sqlite3.IntegrityError as exc:
            raise RunContractError("run already exists; resume its remaining budget") from exc
        store.commit()
        return _project_state(run_id, plan, [])


_VIOLATIONS = frozenset({
    "immutable_field_violation", "risk_or_dsl_violation", "opportunity_clock_mismatch",
    "open_exposure_limit", "holding_limit", "unfilled_or_censored_limit", "rejected_opportunity_limit",
    "invalid_evaluation_data", "stage1_error", "stage2_error",
})


def _load_trials(store: sqlite3.Connection) -> list[dict]:
    trials = []
    for number, proposal, result in store.execute("SELECT * FROM trials ORDER BY number"):
        trial = json.loads(proposal)
        trial.update(number=number, result=json.loads(result) if result is not None else None)
        trials.append(trial)
    return trials


def _project_state(run_id: str, plan: RsiRunPlan, trials: list[dict], stop_reason: str | None = None) -> RsiRunState:
    best = best_score = None
    stagnation = violations = 0
    for trial in trials:
        verdict = trial["result"]
        if verdict is None:
            continue
        score = verdict["score"]
        if score is not None and (best_score is None or score - best_score > plan.thresholds.min_improvement):
            best = trial["candidate"]["candidate_hash"]
            best_score = score
            stagnation = 0
        else:
            stagnation += 1
        if _VIOLATIONS.intersection(verdict["blocker_codes"]):
            violations += 1
    remaining = plan.max_evaluations - len(trials)
    summary = {
        "run_id": run_id, "remaining_budget": remaining, "attempt_count": len(trials),
        "stop_reason": stop_reason, "best_candidate_hash": best, "best_score": best_score,
        "stagnation_count": stagnation, "violation_count": violations, "safety": SAFETY_DECLARATION,
    }
    return RsiRunState(run_id, plan, remaining, tuple(trials), stagnation, violations, stop_reason, best, summary)


def _propose(parent: RsiCandidateNode, trial_seed: int) -> ParameterEdit:
    rng = Random(trial_seed)
    payload = parent.strategy
    choices = _mutable_fields(payload)
    path = rng.choice(tuple(choices))
    low, high, step = choices[path]
    container, key = _at_path(payload, path)
    value = container[key]
    direction = rng.choice((-1, 1))
    if not low <= value + direction * step <= high:
        direction *= -1
    limit = high if direction == 1 else low
    steps = min(8, max(1, math.floor(abs(limit - value) / step + 1e-9)))
    proposed = max(low, min(high, round(value + direction * rng.randint(1, steps) * step, 9)))
    return ParameterEdit(path, int(proposed) if key == "period" else proposed)


def _stop_reason(state: RsiRunState, deadline: float) -> str | None:
    thresholds = state.plan.thresholds
    if time.monotonic() >= deadline:
        return "deadline_reached"
    if state.remaining_budget == 0:
        return "budget_exhausted"
    if state.trials and state.violation_count / len(state.trials) > thresholds.max_violation_rate:
        return "violation_rate_exceeded"
    if state.stagnation_count >= thresholds.stagnation_rounds:
        return "stagnation"
    return None


def _next_trial(state: RsiRunState, seed: RsiCandidateNode) -> tuple[dict, RsiCandidateNode | None]:
    number = len(state.trials)
    trial_seed = int(_digest(_json([state.plan.rng_seed, number])), 16)
    parent = seed
    if state.best_candidate_hash is not None:
        stored = next(trial["candidate"] for trial in state.trials
                      if trial["candidate"] is not None
                      and trial["candidate"]["candidate_hash"] == state.best_candidate_hash)
        parent = RsiCandidateNode(stored["canonical_dsl"], stored["parent_hash"], stored["generation"])
    proposal = {"rng_seed": trial_seed, "edits": [], "candidate": None, "fingerprint": None,
                "parent_candidate_hash": parent.candidate_hash, "safety": SAFETY_DECLARATION}
    if number == 0:
        candidate = seed
    else:
        edit = _propose(parent, trial_seed)
        proposal["edits"] = [asdict(edit)]
        try:
            candidate = mutate_candidate(parent, (edit,))
        except ImmutableFieldViolation:
            return proposal, None
    proposal["candidate"] = asdict(candidate)
    proposal["fingerprint"] = candidate.structure_fingerprint
    return proposal, candidate


def resume_rsi_run(
    path: str | Path, plan: RsiRunPlan, seed: RsiCandidateNode, baseline: RsiCandidateNode, data: RsiDataSlice,
    *, max_steps: int | None = None,
) -> RsiRunState:
    """Continue the identical frozen plan. Interrupted attempts stay charged."""
    contract = _contract(plan, seed, baseline, data)
    if max_steps is not None and (type(max_steps) is not int or max_steps < 0):
        raise ValueError("max_steps must be a nonnegative integer")
    with _run_store(path, create=False) as store:
        header = store.execute("SELECT run_id, contract, wall_deadline, stop_reason FROM run WHERE id = 1").fetchone()
        if header is None or header[1] != contract:
            raise RunContractError("resume contract differs from persisted plan, baseline, or data")
        run_id, _, wall_deadline, previous_stop = header
        if previous_stop is not None:
            return _project_state(run_id, plan, _load_trials(store), previous_stop)
        # The wall bound also preserves the original deadline after a machine reboot.
        deadline = min(plan.deadline_monotonic_s, time.monotonic() + (wall_deadline - time.time()))
        store.execute("UPDATE trials SET result = ? WHERE result IS NULL", (_json(_blocked("interrupted")),))
        trials = _load_trials(store)
        steps = 0
        while True:
            state = _project_state(run_id, plan, trials)
            reason = _stop_reason(state, deadline)
            if reason is not None:
                store.execute("UPDATE run SET stop_reason = ? WHERE id = 1", (reason,))
                return replace(state, stop_reason=reason, handoff_summary={**state.handoff_summary, "stop_reason": reason})
            if max_steps is not None and steps >= max_steps:
                return state
            proposal, candidate = _next_trial(state, seed)
            number = len(state.trials)
            proposal_json = _json(proposal)
            store.execute("INSERT INTO trials VALUES (?, ?, NULL)", (number, proposal_json))
            if candidate is None:
                verdict = _blocked("immutable_field_violation")
            else:
                seen = {trial["fingerprint"] for trial in state.trials}
                verdict = evaluate_candidate(candidate, baseline, data, thresholds=plan.thresholds, costs=plan.costs,
                                             rng_seed=plan.rng_seed, deadline_monotonic_s=deadline,
                                             seen_fingerprints=seen)
            verdict_json = _json(verdict)
            store.execute("UPDATE trials SET result = ? WHERE number = ? AND result IS NULL", (verdict_json, number))
            # Use the wire representation for identical snapshots on either side
            # of a resume, including JSON arrays and nullable outcomes.
            trials.append({**json.loads(proposal_json), "number": number, "result": json.loads(verdict_json)})
            steps += 1
