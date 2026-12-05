"""Statistics for trial-level (clustered) error rates. numpy only.

The statistical unit is an independent trial (or a block of matched trials),
never an individual request: requests inside one burst share connection
state, provider state and time, so they are not independent.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence

import numpy as np

# two-sided 97.5% t quantiles, df 1..60 (beyond: normal)
_T975 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131,
         2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
         2.040, 2.037, 2.035, 2.032, 2.030, 2.028, 2.026, 2.024, 2.023, 2.021, 2.020, 2.018, 2.017, 2.015, 2.014,
         2.013, 2.012, 2.011, 2.010, 2.009, 2.008, 2.007, 2.006, 2.005, 2.004, 2.003, 2.002, 2.002, 2.001, 2.000]


def t975(df: int) -> float:
    return _T975[df - 1] if 1 <= df <= len(_T975) else 1.96


def sign_test(pos: int, neg: int) -> float | None:
    """Exact two-sided binomial sign test; ties are dropped before calling."""
    n = pos + neg
    if n == 0:
        return None
    k = min(pos, neg)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2**n)


def sign_flip_test(diffs: Sequence[float], *, n_resamples: int = 100_000, seed: int = 0, exact_max_n: int = 20) -> float | None:
    """Two-sided paired randomization test of mean(diffs) = 0 by random sign flips.

    Exact enumeration when n <= exact_max_n, otherwise Monte Carlo with
    p = (1 + #{|mean*| >= |mean|}) / (1 + n_resamples).
    """
    d = np.asarray(diffs, dtype=float)
    n = len(d)
    if n == 0:
        return None
    obs = abs(d.mean())
    tol = 1e-12 * max(1.0, obs)
    if n <= exact_max_n:
        signs = ((np.arange(2**n)[:, None] >> np.arange(n)) & 1) * 2 - 1
        stats = np.abs((signs * d).mean(axis=1))
        return float((stats >= obs - tol).mean())
    rng = np.random.default_rng(seed)
    hits = 0
    left = n_resamples
    while left:
        b = min(left, 20_000)
        s = rng.choice((-1.0, 1.0), size=(b, n))
        hits += int((np.abs((s * d).mean(axis=1)) >= obs - tol).sum())
        left -= b
    return (1 + hits) / (1 + n_resamples)


def mean_ci(diffs: Sequence[float]) -> dict:
    d = np.asarray(diffs, dtype=float)
    n = len(d)
    if n < 2:
        return {"n": n, "mean": float(d.mean()) if n else None, "sd": None, "ci95": None}
    m, sd = float(d.mean()), float(d.std(ddof=1))
    h = t975(n - 1) * sd / math.sqrt(n)
    return {"n": n, "mean": m, "sd": sd, "ci95": (m - h, m + h)}


def cluster_bootstrap(clusters: Sequence[tuple[int, int, int, int]], *, n_boot: int = 10_000, seed: int = 0) -> dict:
    """Pooled risk difference and relative risk with a paired-cluster bootstrap.

    clusters: one tuple per matched pair/block (events_t, n_t, events_c, n_c).
    Resamples whole pairs. RR is None when the control has no events.
    """
    a = np.asarray(clusters, dtype=float)
    if a.size == 0:
        return {"n_clusters": 0}
    et, nt, ec, nc = a.T
    rd = et.sum() / nt.sum() - ec.sum() / nc.sum()
    rr = (et.sum() / nt.sum()) / (ec.sum() / nc.sum()) if ec.sum() > 0 else None
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(a), size=(n_boot, len(a)))
    bt, bnt, bc, bnc = et[idx].sum(1), nt[idx].sum(1), ec[idx].sum(1), nc[idx].sum(1)
    brd = bt / bnt - bc / bnc
    out = {"n_clusters": len(a), "risk_t": float(et.sum() / nt.sum()), "risk_c": float(ec.sum() / nc.sum()),
           "events_t": int(et.sum()), "n_t": int(nt.sum()), "events_c": int(ec.sum()), "n_c": int(nc.sum()),
           "risk_difference": float(rd), "rd_ci95_boot": (float(np.quantile(brd, 0.025)), float(np.quantile(brd, 0.975))),
           "relative_risk": None if rr is None else float(rr), "rr_ci95_boot": None,
           "rr_note": "not estimable: no control events" if rr is None else None}
    if rr is not None:
        ok = bc > 0
        brr = (bt[ok] / bnt[ok]) / (bc[ok] / bnc[ok])
        out["rr_ci95_boot"] = (float(np.quantile(brr, 0.025)), float(np.quantile(brr, 0.975)))
        out["rr_boot_dropped"] = int((~ok).sum())
    return out


def rule_of_three_upper(n: int) -> float | None:
    """Approximate one-sided 95% upper bound on a rate with 0 events in n."""
    return 3.0 / n if n else None


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 3 or np.all(x == x[0]) or np.all(y == y[0]):
        return None

    def rank(v):
        order = v.argsort(kind="mergesort")
        r = np.empty(len(v))
        r[order] = np.arange(len(v))
        for val in np.unique(v):  # average ties
            m = v == val
            r[m] = r[m].mean()
        return r

    rx, ry = rank(x), rank(y)
    return float(np.corrcoef(rx, ry)[0, 1])


def dispersion_index(counts: Sequence[int], n_per_trial: Sequence[int]) -> float | None:
    """Variance-to-binomial-variance ratio of per-trial event counts (1 = independent requests)."""
    c, n = np.asarray(counts, float), np.asarray(n_per_trial, float)
    if len(c) < 2 or c.sum() == 0:
        return None
    p = c.sum() / n.sum()
    expected_var = (n * p * (1 - p)).mean()
    return float(c.var(ddof=1) / expected_var) if expected_var > 0 else None


# ---------------------------------------------------------------------------
# Power by simulation
# ---------------------------------------------------------------------------
def power_paired(draw_diffs: Callable[[np.random.Generator, int], np.ndarray], n_pairs: int, *, alpha: float = 0.05,
                 n_sim: int = 2000, n_perm: int = 2000, seed: int = 0) -> float:
    """Share of simulated studies with n_pairs pairs in which the two-sided
    sign-flip test rejects at alpha. `draw_diffs(rng, n)` returns n paired differences."""
    rng = np.random.default_rng(seed)
    rej = 0
    for _ in range(n_sim):
        d = draw_diffs(rng, n_pairs)
        obs = abs(d.mean())
        if obs == 0:
            continue
        s = rng.choice((-1.0, 1.0), size=(n_perm, n_pairs))
        p = (1 + int((np.abs((s * d).mean(axis=1)) >= obs - 1e-12 * obs).sum())) / (1 + n_perm)
        rej += p <= alpha
    return rej / n_sim


def zero_inflated_draw(p_any_t: float, p_any_c: float, pos_rates_t: Sequence[float], pos_rates_c: Sequence[float] = ()):
    """Planning model for per-trial 503 shares: each trial has a 503 episode with
    probability p_any; if so its share is resampled from the observed positive shares."""
    pt, pc = np.asarray(pos_rates_t, float), np.asarray(pos_rates_c if len(pos_rates_c) else pos_rates_t, float)

    def draw(rng: np.random.Generator, n: int) -> np.ndarray:
        t = np.where(rng.random(n) < p_any_t, rng.choice(pt, n), 0.0)
        c = np.where(rng.random(n) < p_any_c, rng.choice(pc, n), 0.0)
        return t - c

    return draw
