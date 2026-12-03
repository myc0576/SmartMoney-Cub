"""Deterministic statistics for scientific evaluation."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta

__all__ = [
    "normal_cdf", "brier_score", "log_loss", "wilson_ci",
    "mcnemar_test", "purged_embargoed_splits",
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
