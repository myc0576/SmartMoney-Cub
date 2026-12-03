"""Point-in-time style description and training-fold-only candidate fitting."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from statistics import mean, median, stdev
from types import SimpleNamespace
from typing import Iterable, Mapping, Sequence

from smartmoney_cub_harness.decision_quality import _distribution, holding_drawdown_pct
from smartmoney_cub_harness.episodes import PositionEpisode
from smartmoney_cub_harness.outcome_v2 import _prices, _time, finite_number, validate_pit_row
from smartmoney_cub_harness.schemas import SAFETY_DECLARATION
from smartmoney_cub_harness.stats import _quantile, paired_block_bootstrap_diff, purged_embargoed_splits
from smartmoney_cub_harness.trader.backtest.dsl_v2 import DecisionStump, STUMP_INDICATORS, indicator_series_v2

STYLE_SCHEMA = "smartmoney_cub_style.v1"
MIN_LEAF_SAMPLES = 10
MIN_EPISODES = 30
MIN_COVERAGE = .8
BUCKETS = {
    "holding_days": (1, 5, 20), "scaling_in_count": (1, 2), "scaling_out_count": (1, 2),
    "holding_drawdown_pct": (2, 5, 10), "entry_percentile": (25, 50, 75),
    "fee_bps": (10, 25, 50), "benchmark_trend_pct": (-2, 2),
    "benchmark_volatility_pct": (1, 2),
}


def _history(rows: Iterable[dict], cutoff: datetime, instrument: str, market: str,
             adjustment: str) -> list[dict]:
    checked = []
    sessions = set()
    previous = None
    timezone = None
    for row in rows:
        validate_pit_row(row, cutoff)
        start, end = _time(row["bar_start_at"]), _time(row["bar_end_at"])
        if (row["instrument_id"] != instrument or row["market"] != market
                or row["adjustment_basis"] != adjustment or (timezone is not None and row["timezone"] != timezone)
                or (previous is not None and start < previous) or row["session_id"] in sessions):
            raise ValueError("style history requires ordered, nonoverlapping, same-basis session rows")
        previous = end
        timezone = row["timezone"]
        sessions.add(row["session_id"])
        checked.append(row)
    return checked


def extract_entry_features(
    episode: PositionEpisode, history: Iterable[dict], *, entry_asof: datetime | str | None = None,
    benchmark_instrument: str | None = None, benchmark_history: Iterable[dict] = (),
) -> dict:
    """Use only completed, verified sessions available at entry_asof."""
    asof = _time(entry_asof) if isinstance(entry_asof, str) else entry_asof or episode.entry_at
    values = dict.fromkeys((*STUMP_INDICATORS, "entry_percentile", "benchmark_trend_pct",
                            "benchmark_volatility_pct"))
    if episode.left_truncated or episode.corporate_action_flag or episode.entry_at is None or not episode.entry_at.tzinfo:
        return {"status": "insufficient_pit", "values": values, "safety": SAFETY_DECLARATION}
    if not isinstance(asof, datetime) or asof.utcoffset() is None or asof > episode.entry_at:
        raise ValueError("style feature cutoff must be aware and on or before entry")
    checked = _history(history, asof, episode.instrument_id, episode.market, episode.adjustment_basis)
    prices = [SimpleNamespace(open=op, high=hi, low=lo, close=close)
              for op, hi, lo, close in map(_prices, checked)]
    benchmark = []
    if benchmark_instrument:
        benchmark = _history(benchmark_history, asof, benchmark_instrument, episode.market, episode.adjustment_basis)
    if prices:
        for name, series in indicator_series_v2(tuple(STUMP_INDICATORS.values()), prices).items():
            values[name] = series[-1] if finite_number(series[-1]) else None
    if len(prices) >= 21:
        previous = [bar.close for bar in prices[-21:-1]]
        last = prices[-1].close
        values["entry_percentile"] = 100 * mean((price < last) + .5 * (price == last) for price in previous)
    if len(benchmark) >= 21:
        closes = [_prices(row)[-1] for row in benchmark[-21:]]
        values["benchmark_trend_pct"] = 100 * (closes[-1] / closes[0] - 1)
        values["benchmark_volatility_pct"] = 100 * stdev(right / left - 1 for left, right in zip(closes, closes[1:]))
    starts = [_time(rows[0]["bar_start_at"]) for rows in (checked, benchmark) if rows]
    return {"status": "ok" if any(value is not None for value in values.values()) else "insufficient_pit",
            "values": values, "decision_asof": asof, "feature_start_at": min(starts, default=asof),
            "safety": SAFETY_DECLARATION}


@dataclass(frozen=True)
class StyleSample:
    episode_id: str
    window: Mapping[str, datetime]
    features: Mapping[str, float | None]
    outcome: float
    block_id: str


def _preprocessing(train: Sequence[StyleSample]) -> dict:
    result = {}
    for feature in (*STUMP_INDICATORS, "entry_percentile", "benchmark_trend_pct", "benchmark_volatility_pct"):
        values = sorted(sample.features[feature] for sample in train if finite_number(sample.features.get(feature)))
        if not values:
            continue
        lower, upper = (_quantile(values, probability) for probability in (.25, .75))
        result[feature] = {"median_imputation": median(values), "iqr_scale": upper - lower or 1,
                           "bucket_thresholds": [lower, median(values), upper], "support": len(values),
                           "missing": len(train) - len(values)}
    return result


def _fit_stump(train: Sequence[StyleSample], preprocessing: Mapping, min_leaf: int) -> tuple | None:
    best = None
    for feature in STUMP_INDICATORS:
        if feature not in preprocessing:
            continue
        params = preprocessing[feature]
        observed = sorted((sample.features[feature], sample.outcome) for sample in train
                          if finite_number(sample.features.get(feature)))
        baseline = median([value for _, value in observed]) if observed else 0.0
        baseline_error = sum(abs(value - baseline) for _, value in observed)
        for split in range(min_leaf, len(observed) - min_leaf + 1):
            threshold, following = observed[split - 1][0], observed[split][0]
            # A split must remain distinct on the fitted robust scale.
            if (threshold - params["median_imputation"]) / params["iqr_scale"] >= (
                following - params["median_imputation"]
            ) / params["iqr_scale"]:
                continue
            left, right = observed[:split], observed[split:]
            left_prediction = median([value for _, value in left])
            right_prediction = median([value for _, value in right])
            error = sum(abs(value - left_prediction) for _, value in left) + sum(
                abs(value - right_prediction) for _, value in right)
            improvement = (baseline_error - error) / len(observed)
            if improvement <= 0 or (best is not None and best[0] >= improvement):
                continue
            operator = "lte" if left_prediction > right_prediction else "gt"
            best = (improvement, DecisionStump(feature, threshold, operator, len(left), len(right)),
                    left_prediction, right_prediction)
    return best


def fit_style_model(
    samples: Sequence[StyleSample], *, n_splits: int = 5,
    embargo: timedelta = timedelta(), min_leaf_samples: int = MIN_LEAF_SAMPLES,
) -> dict:
    """Walk-forward evaluation with complete label-window purging before fit.

    Report training statistics and fold predictions for audit. Missing entry
    signals abstain in both the candidate and the compiled strategy. Fold
    medians impute only the descriptive validation profiles.
    """
    if type(min_leaf_samples) is not int or min_leaf_samples < MIN_LEAF_SAMPLES:
        raise ValueError("min_leaf_samples must be at least 10")
    if type(n_splits) is not int or n_splits < 2 or embargo < timedelta():
        raise ValueError("expected at least two folds and a nonnegative embargo")
    if any(not finite_number(sample.outcome) or not isinstance(sample.block_id, str) or not sample.block_id
           for sample in samples):
        raise ValueError("samples require finite outcomes and declared time block IDs")
    if len({sample.episode_id for sample in samples}) != len(samples):
        raise ValueError("style sample episode IDs must be unique")
    times = {sample.window.get("decision_asof") for sample in samples}
    result = {"schema": STYLE_SCHEMA, "safety": SAFETY_DECLARATION, "status": "insufficient_samples",
              "sample_count": len(samples), "folds": [], "candidate": None}
    if len(samples) < max(MIN_EPISODES, 2 * min_leaf_samples) or len(times) < n_splits:
        return result
    samples = sorted(samples, key=lambda sample: sample.window["decision_asof"])
    windows = [sample.window for sample in samples]
    challenger, baseline, blocks = [], [], []
    tested = 0
    fitted = []
    for train, test in purged_embargoed_splits(windows, n_splits=n_splits, embargo=embargo):
        first_decision = windows[test[0]]["decision_asof"]
        prior = [index for index in train
                 if max(value for value in windows[index].values() if value is not None) + embargo < first_decision]
        training = [samples[index] for index in prior]
        preprocessing = _preprocessing(training)
        fold = {
            "train_ids": [sample.episode_id for sample in training],
            "test_ids": [samples[index].episode_id for index in test],
            "purged_prior_ids": [sample.episode_id for index, sample in enumerate(samples)
                                 if windows[index]["decision_asof"] < first_decision and index not in prior],
            "preprocessing": preprocessing,
            "status": "insufficient_samples", "stump": None, "validation_profiles": {},
        }
        result["folds"].append(fold)
        for name, params in preprocessing.items():
            edges = params["bucket_thresholds"]
            counts = [0] * (len(edges) + 1)
            for index in test:
                value = samples[index].features.get(name)
                if not finite_number(value):
                    value = params["median_imputation"]
                bucket = sum(value > edge for edge in edges)
                counts[bucket] += 1
            fold["validation_profiles"][name] = counts
        if not any(preprocessing.get(feature, {}).get("support", 0) >= 2 * min_leaf_samples
                   for feature in STUMP_INDICATORS):
            continue
        model = _fit_stump(training, preprocessing, min_leaf_samples)
        tested += len(test)
        if model is None:
            fold["status"] = "no_effect"
            continue
        _, stump, left, right = model
        fold.update(status="ok", stump=asdict(stump), left_prediction=left, right_prediction=right)
        baseline_prediction = median(sample.outcome for sample in training if finite_number(sample.features.get(stump.feature)))
        differences = []
        for index in test:
            row = samples[index]
            value = row.features.get(stump.feature)
            if not finite_number(value):
                continue
            estimate = left if value <= stump.threshold else right
            actual_score = -abs(row.outcome - estimate)
            baseline_score = -abs(row.outcome - baseline_prediction)
            challenger.append(actual_score)
            baseline.append(baseline_score)
            differences.append(actual_score - baseline_score)
            blocks.append(row.block_id)
        improvement = mean(differences) if differences else None
        fold.update(mature_samples=len(differences), mean_improvement=improvement)
        fitted.append((stump, improvement))
    evidence = paired_block_bootstrap_diff(challenger, baseline, blocks)
    coverage = len(challenger) / tested if tested else 0.0
    result.update(coverage=coverage, oos_paired_improvement=evidence)
    if all(fold["status"] == "insufficient_samples" for fold in result["folds"]):
        return result
    if not fitted:
        return {**result, "status": "no_effect"}
    result["status"] = "inconclusive"
    newest = fitted[-1][0]
    if (evidence["status"] == "ok" and evidence["ci_lower"] > 0 and coverage >= MIN_COVERAGE
            and len(fitted) >= 2 and result["folds"][-1]["status"] == "ok"
            and all(improvement is not None and improvement > 0
                    and (stump.feature, stump.operator) == (newest.feature, newest.operator)
                    for stump, improvement in fitted)):
        result.update(status="candidate", candidate=asdict(newest))
    return result


def analyze_style(
    episodes: Iterable[PositionEpisode], *, evidence: Mapping[str, Mapping] | None = None,
    n_splits: int = 5, embargo: timedelta = timedelta(),
) -> dict:
    """Describe prespecified buckets and optionally evaluate chronological labels.

    Each episode's optional evidence declares strict PIT history and a label
    window with label_available_at. Additional Phase 1 interval endpoints
    extend that window. A verified holding_path and observation_asof supply
    descriptive drawdown and never enter stump features.
    """
    rows = []
    samples = []
    for episode in episodes:
        data = (evidence or {}).get(episode.episode_id, {})
        if episode.left_truncated or episode.corporate_action_flag:
            continue
        extracted = extract_entry_features(
            episode, data.get("history", ()), entry_asof=data.get("entry_asof"),
            benchmark_instrument=data.get("benchmark_instrument"), benchmark_history=data.get("benchmark_history", ()),
        )
        cost = sum(fill.amount for fill in episode.entry_fills)
        observed_at = _time(data["observation_asof"]) if data.get("observation_asof") else None
        drawdown = holding_drawdown_pct(episode, data, observed_at)
        values = {**extracted["values"], "holding_days": episode.holding_days,
                  "scaling_in_count": episode.scaling_in_count,
                  "scaling_out_count": episode.scaling_out_count if episode.status == "closed" else None,
                  "fee_bps": float(10000 * episode.total_fees / cost) if episode.fees_known and cost else None,
                  "holding_drawdown_pct": drawdown}
        rows.append((episode, values))
        label = data.get("label_window")
        if (label and episode.status == "closed" and episode.fees_known and episode.exit_at is not None
                and episode.exit_at.tzinfo is not None and extracted["status"] == "ok"):
            window = {key: _time(value) for key, value in label.items() if key in {
                "label_available_at", "horizon_end_at", "mae_mfe_end_at", "post_window_end_at",
                "first_sellable_at", "earliest_fill_at",
            } and value is not None}
            available = window.get("label_available_at")
            if available is None or available < episode.exit_at:
                raise ValueError("style label must mature on or after exit")
            # Prior PIT bars supply features for both folds. The supervised
            # window starts at decision and ends after every label component.
            window.update(decision_asof=extracted["decision_asof"], exit_time=episode.exit_at)
            entry_basis = cost + sum(fill.fee for fill in episode.entry_fills)
            outcome = float(100 * episode.net_pnl / entry_basis)
            samples.append(StyleSample(episode.episode_id, window, extracted["values"], outcome,
                                       data.get("block_id", extracted["decision_asof"].strftime("%Y-%m"))))
    rows.sort(key=lambda row: (row[0].entry_fills[0].trade_date, row[0].entry_at.isoformat() if row[0].entry_at else ""))
    profiles = {}
    for name, thresholds in BUCKETS.items():
        groups = [[] for _ in range(len(thresholds) + 1)]
        period_counts = [[0] * len(groups) for _ in range(3)]
        support_by_period = [0, 0, 0]
        for index, (_, row) in enumerate(rows):
            value = row.get(name)
            if value is None:
                continue
            bucket = sum(value >= threshold for threshold in thresholds)
            groups[bucket].append(value)
            period = 3 * index // len(rows)
            period_counts[period][bucket] += 1
            support_by_period[period] += 1
        profiles[name] = {"thresholds": thresholds, "buckets": [_distribution(group) for group in groups],
                          "data_missing": len(rows) - sum(support_by_period),
                          "chronological_tercile_support": support_by_period,
                          "chronological_tercile_bucket_shares": [
                              [count / support if support else None for count in counts]
                              for counts, support in zip(period_counts, support_by_period)]}
    report = fit_style_model(samples, n_splits=n_splits, embargo=embargo)
    return {**report, "descriptive_episodes": len(rows), "profiles": profiles,
            "exploratory_observation": {"source": "trader.insight.extract_edges", "candidate_eligible": False}}
