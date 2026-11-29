"""Percentile bootstrap confidence intervals over runs (METHOD §6)."""

from __future__ import annotations

import random
import statistics
from typing import Sequence

N_RESAMPLES = 10_000


def _clean(xs: Sequence[float | None]) -> list[float]:
    return [float(x) for x in xs if x is not None]


def mean(xs: Sequence[float | None]) -> float | None:
    c = _clean(xs)
    return statistics.fmean(c) if c else None


def ci_mean(xs: Sequence[float | None], level: float = 0.95, seed: int = 0) -> tuple[float, float] | None:
    c = _clean(xs)
    if not c:
        return None
    if len(c) == 1 or len(set(c)) == 1:
        return (c[0], c[0]) if len(set(c)) == 1 else (c[0], c[0])
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(c, k=len(c))) for _ in range(N_RESAMPLES))
    lo = means[int((1 - level) / 2 * N_RESAMPLES)]
    hi = means[min(N_RESAMPLES - 1, int((1 + level) / 2 * N_RESAMPLES))]
    return (lo, hi)


def ci_diff(a: Sequence[float | None], b: Sequence[float | None], level: float = 0.95,
            seed: int = 0) -> tuple[float, float] | None:
    """CI of mean(a) - mean(b), resampling the two groups independently."""
    ca, cb = _clean(a), _clean(b)
    if not ca or not cb:
        return None
    rng = random.Random(seed)
    diffs = sorted(statistics.fmean(rng.choices(ca, k=len(ca))) - statistics.fmean(rng.choices(cb, k=len(cb)))
                   for _ in range(N_RESAMPLES))
    return (diffs[int((1 - level) / 2 * N_RESAMPLES)], diffs[min(N_RESAMPLES - 1, int((1 + level) / 2 * N_RESAMPLES))])


def ci_ratio(a: Sequence[float | None], b: Sequence[float | None], level: float = 0.95,
             seed: int = 0) -> tuple[float, float] | None:
    """CI of mean(a) / mean(b)."""
    ca, cb = _clean(a), _clean(b)
    if not ca or not cb:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(N_RESAMPLES):
        mb = statistics.fmean(rng.choices(cb, k=len(cb)))
        if mb:
            vals.append(statistics.fmean(rng.choices(ca, k=len(ca))) / mb)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    return (vals[int((1 - level) / 2 * n)], vals[min(n - 1, int((1 + level) / 2 * n))])


def slope(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None
