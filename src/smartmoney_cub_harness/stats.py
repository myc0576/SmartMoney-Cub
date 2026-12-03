"""Deterministic statistics for scientific evaluation."""

from __future__ import annotations

import math
import sys
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from random import Random

from smartmoney_cub_harness.schemas import SAFETY_DECLARATION

__all__ = [
    "normal_cdf", "brier_score", "log_loss", "wilson_ci",
    "mcnemar_test", "purged_embargoed_splits",
    "paired_block_bootstrap_diff", "holm_bonferroni", "benjamini_yekutieli",
]

LOG_LOSS_EPS = 1e-6


def normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _probability_pairs(
    probabilities: Sequence[float], targets: Sequence[float],
) -> Iterator[tuple[float, float]]:
    if len(probabilities) != len(targets) or not probabilities:
        raise ValueError("expected equally sized, nonempty probability and target sequences")
    for p, y in zip(probabilities, targets):
        if not all(isinstance(value, (int, float)) and 0 <= value <= 1 for value in (p, y)):
            raise ValueError("probabilities and targets must be finite and in [0, 1]")
        yield p, y


def brier_score(probabilities: Sequence[float], targets: Sequence[float]) -> float:
    return math.fsum((p - y) ** 2 for p, y in _probability_pairs(probabilities, targets)) / len(targets)


def log_loss(probabilities: Sequence[float], targets: Sequence[float]) -> float:
    def term(p: float, y: float) -> float:
        clipped = min(max(p, LOG_LOSS_EPS), 1.0 - LOG_LOSS_EPS)
        return -(y * math.log(clipped) + (1 - y) * math.log1p(-clipped))

    return math.fsum(term(p, y) for p, y in _probability_pairs(probabilities, targets)) / len(targets)


def wilson_ci(successes: int, trials: int, *, z: float = 1.959963984540054) -> tuple[float, float]:
    if type(successes) is not int or type(trials) is not int or not 0 <= successes <= trials or trials <= 0:
        raise ValueError("Wilson interval requires 0 <= successes <= positive trials")
    if not math.isfinite(z) or z <= 0:
        raise ValueError("z must be finite and positive")
    rate = successes / trials
    z_squared = z * z
    denom = 1 + z_squared / trials
    center = (rate + z_squared / (2 * trials)) / denom
    radius = z * math.sqrt(rate * (1 - rate) / trials + z_squared / (4 * trials**2)) / denom
    return (max(0.0, center - radius), min(1.0, center + radius))


def mcnemar_test(system_matches: Sequence[bool], baseline_matches: Sequence[bool]) -> dict:
    if len(system_matches) != len(baseline_matches):
        raise ValueError("McNemar test requires paired matches")
    if any(type(match) is not bool for matches in (system_matches, baseline_matches) for match in matches):
        raise ValueError("McNemar test requires boolean matches")
    b = sum(system and not base for system, base in zip(system_matches, baseline_matches))
    c = sum(base and not system for system, base in zip(system_matches, baseline_matches))
    total = b + c
    statistic = max(0, abs(b - c) - 1) ** 2 / total if total else 0.0
    if total < 25:
        p_value = min(1.0, 2 * sum(math.comb(total, k) for k in range(min(b, c) + 1)) / 2**total)
        method = "exact_binomial"
    else:
        p_value = math.erfc(math.sqrt(statistic / 2))
        method = "chi_squared_continuity_corrected"
    return {"statistic": statistic, "p_value": p_value, "b": b, "c": c, "method": method}


def purged_embargoed_splits(
    windows: Sequence[Mapping[str, datetime | None]], *, n_splits: int, embargo: timedelta = timedelta(),
) -> Iterator[tuple[list[int], list[int]]]:
    """Split chronological samples into contiguous test folds without leaking across windows.

    Each window requires aware decision_asof and label_available_at timestamps.
    Optional feature_start_at and horizon_end_at, mae_mfe_end_at, post_window_end_at,
    first_sellable_at, earliest_fill_at, exit_time extend its closed interval.
    Equal decision times stay in the same fold. Train-only transforms must be
    fitted by the caller after splitting.
    """
    if type(n_splits) is not int or n_splits < 2 or embargo < timedelta():
        raise ValueError("at least two splits and a nonnegative embargo are required")

    def timestamp(value: datetime | None) -> datetime:
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("split times must be timezone-aware datetimes")
        return value

    intervals = []
    groups: list[list[int]] = []
    previous = None
    end_fields = (
        "horizon_end_at", "mae_mfe_end_at", "post_window_end_at", "first_sellable_at",
        "earliest_fill_at", "exit_time",
    )
    for index, window in enumerate(windows):
        decision = timestamp(window.get("decision_asof"))
        label = timestamp(window.get("label_available_at"))
        start = timestamp(window.get("feature_start_at", decision))
        extra_ends = [timestamp(window[field]) for field in end_fields if window.get(field) is not None]
        if start > decision or label < decision or (previous is not None and decision < previous):
            raise ValueError("inconsistent or out-of-order sample window")
        intervals.append((start, max([label, *extra_ends])))
        if previous != decision:
            groups.append([])
        groups[-1].append(index)
        previous = decision

    if n_splits > len(groups):
        raise ValueError("more splits than distinct decision times")
    for fold in range(n_splits):
        test = [
            index
            for group in groups[fold * len(groups) // n_splits:(fold + 1) * len(groups) // n_splits]
            for index in group
        ]
        test_start = min(intervals[index][0] for index in test)
        test_end = max(intervals[index][1] for index in test) + embargo
        train = [index for index, (start, end) in enumerate(intervals) if end < test_start or start > test_end]
        yield train, test


def paired_block_bootstrap_diff(
    challenger_series: Sequence[float], baseline_series: Sequence[float],
    block_ids: Sequence[str | int], *, n_resamples: int = 2000,
    alpha: float = 0.05, seed: int = 42,
) -> dict:
    """Bootstrap the mean paired difference, drawing whole opportunity blocks.

    Each draw has the original number of blocks. The mean's denominator is
    the number of paired opportunities in that draw, including repeated blocks.
    """
    if not len(challenger_series) == len(baseline_series) == len(block_ids):
        raise ValueError("paired series and block IDs must have the same length")
    if type(n_resamples) is not int or n_resamples < 1 or type(seed) is not int:
        raise ValueError("expected positive n_resamples and an integer seed")
    _unit_interval(alpha, "alpha", interior=True)
    blocks: dict[str | int, list[float]] = {}
    for challenger, baseline, block in zip(challenger_series, baseline_series, block_ids):
        if not all(_finite(value) for value in (challenger, baseline)):
            raise ValueError("paired observations must be finite numbers")
        if type(block) not in (str, int) or block == "":
            raise ValueError("block IDs must be nonempty strings or integers")
        difference = float(challenger) - float(baseline)
        if not math.isfinite(difference):
            raise ValueError("paired difference must be finite")
        blocks.setdefault(block, []).append(difference)
    count = len(block_ids)
    estimate = math.fsum(diff / count for diffs in blocks.values() for diff in diffs) if count else None
    result = {
        "status": "ok" if len(blocks) >= 5 else "inconclusive",
        "n_blocks": len(blocks), "n_pairs": count, "estimate": estimate,
        "alpha": alpha, "ci": None, "ci_lower": None,
        "safety": SAFETY_DECLARATION,
    }
    if len(blocks) < 5:
        return result
    rng = Random(seed)
    population = tuple(blocks.values())
    samples = []
    for _ in range(n_resamples):
        draw = rng.choices(population, k=len(population))
        size = sum(map(len, draw))
        samples.append(math.fsum(diff / size for diffs in draw for diff in diffs))
    samples.sort()
    interval = (_quantile(samples, alpha / 2), _quantile(samples, 1 - alpha / 2))
    return {**result, "ci": interval, "ci_lower": interval[0]}


def _finite(value: object) -> bool:
    return type(value) in (int, float) and -math.inf < value < math.inf and abs(value) <= sys.float_info.max


def _unit_interval(value: float, name: str, *, interior: bool = False) -> None:
    if (not _finite(value) or not 0 <= value <= 1 or (interior and value in (0, 1))):
        raise ValueError(f"{name} must be a finite number in {'(0, 1)' if interior else '[0, 1]'}")


def _quantile(ordered: Sequence[float], probability: float) -> float:
    index = (len(ordered) - 1) * probability
    lower = int(index)
    fraction = index - lower
    return ordered[lower] * (1 - fraction) + ordered[math.ceil(index)] * fraction


def holm_bonferroni(p_values: Sequence[float], *, alpha: float = 0.05) -> dict:
    """Control family-wise error for a preregistered family, in input order."""
    return _adjust_family(p_values, level=alpha, method="holm_bonferroni")


def benjamini_yekutieli(p_values: Sequence[float], *, q: float = 0.10) -> dict:
    """Control FDR under arbitrary dependence for a preregistered family."""
    return _adjust_family(p_values, level=q, method="benjamini_yekutieli")


def _adjust_family(p_values: Sequence[float], *, level: float, method: str) -> dict:
    holm = method == "holm_bonferroni"
    _unit_interval(level, "alpha" if holm else "q", interior=True)
    for p in p_values:
        _unit_interval(p, "p value")
    order = sorted(range(len(p_values)), key=p_values.__getitem__)
    size = len(order)
    adjusted = [0.0] * size
    if holm:
        previous = 0.0
        for rank, index in enumerate(order):
            previous = min(1.0, max(previous, p_values[index] * (size - rank)))
            adjusted[index] = previous
    else:
        harmonic = math.fsum(1 / rank for rank in range(1, size + 1))
        previous = 1.0
        for rank in range(size, 0, -1):
            index = order[rank - 1]
            previous = min(previous, p_values[index] * size * harmonic / rank)
            adjusted[index] = previous
    return {"method": method, "family_size": size, "level": level,
            "adjusted_p_values": adjusted, "rejected": [p <= level for p in adjusted],
            "safety": SAFETY_DECLARATION}
