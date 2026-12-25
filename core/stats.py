"""
core/stats.py — statistics used by the experiment runner (§4.5, TABLE X)
=========================================================================
Pure-Python, no SciPy needed on the Pi.

  summarize()            median, IQR, p95, mean, min, max, n
  bootstrap_ci_median()  percentile-bootstrap 95 % CI of the median (seeded)
  wilson_interval()      95 % Wilson score interval for a proportion
  wilcoxon_signed_rank() paired test (normal approximation with tie and
                         continuity correction; exact for n ≤ 20 is not
                         needed for the planned 30+ repetitions)
"""
from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Sequence, Tuple


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, q in [0, 100] (same as numpy default)."""
    if not values:
        raise ValueError("percentile of empty sequence")
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(xs[lo])
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def median(values: Sequence[float]) -> float:
    return percentile(values, 50.0)


def bootstrap_ci_median(
    values: Sequence[float], n_boot: int = 2000, alpha: float = 0.05, seed: int = 12345,
) -> Tuple[float, float]:
    if not values:
        raise ValueError("bootstrap of empty sequence")
    rng = random.Random(seed)
    xs = list(values)
    n = len(xs)
    meds = sorted(median([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(n_boot))
    return percentile(meds, 100 * alpha / 2), percentile(meds, 100 * (1 - alpha / 2))


def summarize(values: Sequence[float], with_ci: bool = True) -> Dict[str, Optional[float]]:
    if not values:
        return {"n": 0, "median": None, "iqr": None, "p95": None, "mean": None,
                "min": None, "max": None, "ci95_median": None}
    q1, q3 = percentile(values, 25), percentile(values, 75)
    out = {
        "n": len(values),
        "median": round(median(values), 3),
        "q1": round(q1, 3),
        "q3": round(q3, 3),
        "iqr": round(q3 - q1, 3),
        "p95": round(percentile(values, 95), 3),
        "mean": round(sum(values) / len(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }
    if with_ci:
        lo, hi = bootstrap_ci_median(values)
        out["ci95_median"] = [round(lo, 3), round(hi, 3)]
    return out


def wilson_interval(successes: int, n: int, z: float = 1.959964) -> Tuple[Optional[float], Optional[float]]:
    """95 % Wilson score interval for successes / n (returned as fractions)."""
    if n == 0:
        return None, None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def proportion(successes: int, n: int) -> Dict[str, Optional[float]]:
    """Percentage with its count and Wilson interval — counts are always reported."""
    lo, hi = wilson_interval(successes, n)
    return {
        "count": successes,
        "n": n,
        "pct": round(100.0 * successes / n, 2) if n else None,
        "wilson95_pct": [round(100 * lo, 2), round(100 * hi, 2)] if n else None,
    }


def _normal_sf(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2))


def wilcoxon_signed_rank(x: Sequence[float], y: Sequence[float]) -> Dict[str, Optional[float]]:
    """
    Paired two-sided Wilcoxon signed-rank test of x vs y.
    Zero differences are dropped (Wilcoxon's method); ties get average ranks
    and the variance is tie-corrected.
    """
    if len(x) != len(y):
        raise ValueError("wilcoxon_signed_rank needs paired samples of equal length")
    diffs = [a - b for a, b in zip(x, y) if a != b]
    n = len(diffs)
    if n == 0:
        return {"n": 0, "w_plus": 0.0, "w_minus": 0.0, "z": 0.0, "p_value": 1.0}

    order = sorted(range(n), key=lambda i: abs(diffs[i]))
    ranks = [0.0] * n
    tie_term = 0.0
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(diffs[order[j + 1]]) == abs(diffs[order[i]]):
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        t = j - i + 1
        tie_term += t ** 3 - t
        i = j + 1

    w_plus = sum(r for r, d in zip(ranks, diffs) if d > 0)
    w_minus = sum(r for r, d in zip(ranks, diffs) if d < 0)
    mean_w = n * (n + 1) / 4.0
    var_w = n * (n + 1) * (2 * n + 1) / 24.0 - tie_term / 48.0
    if var_w <= 0:
        return {"n": n, "w_plus": w_plus, "w_minus": w_minus, "z": 0.0, "p_value": 1.0}
    w = min(w_plus, w_minus)
    z = (abs(w - mean_w) - 0.5) / math.sqrt(var_w)
    z = max(z, 0.0)
    p = min(1.0, 2 * _normal_sf(z))
    return {"n": n, "w_plus": w_plus, "w_minus": w_minus, "z": round(z, 4), "p_value": round(p, 6)}
