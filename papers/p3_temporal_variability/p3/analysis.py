"""Window aggregates and the pre-registered P3.0 analyses (docs/PREREGISTRATION.md). numpy only.

    python -m p3.analysis [RUN_DIR]     -> experiments/summaries/p3_0_analysis.json

The statistical unit is the measurement window. Requests within a window are never treated as
independent observations of the temporal question; per-request tests appear only inside the
"naive benchmark detector" of RQ3, where they model what a typical benchmark does.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from p3 import paths

NY = ZoneInfo("America/New_York")
PHASES = ("baseline", "fixed")


# ---------------------------------------------------------------------------
# Small-sample-aware quantiles
# ---------------------------------------------------------------------------
def _binom_cdf(k: int, n: int, p: float) -> float:
    return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k + 1))


def quantile_ci(xs, q: float, level: float = 0.95) -> dict:
    """Distribution-free CI for the q-quantile from order statistics (exact binomial ranks)."""
    x = np.sort(np.asarray([v for v in xs if v is not None], float))
    n = len(x)
    if n == 0:
        return {"est": None, "lo": None, "hi": None, "n": 0, "reliable": False}
    est = float(np.quantile(x, q))
    a = (1 - level) / 2
    lo_r = hi_r = None
    for r in range(n + 1):                      # largest r with P(B <= r-1) <= a  -> x_(r)
        if _binom_cdf(r - 1, n, q) <= a if r > 0 else True:
            lo_r = r
    for s in range(n, -1, -1):                  # smallest s with P(B >= s) <= a  -> x_(s)
        if 1 - _binom_cdf(s - 1, n, q) <= a:
            hi_r = s
    lo = float(x[lo_r - 1]) if lo_r and lo_r >= 1 else None
    hi = float(x[hi_r - 1]) if hi_r and hi_r <= n else None
    return {"est": est, "lo": lo, "hi": hi, "n": n, "reliable": lo is not None and hi is not None}


def _pct(xs) -> dict:
    v = [x for x in xs if x is not None]
    out = {f"p{int(q * 100)}": (float(np.quantile(v, q)) if v else None) for q in (0.5, 0.95, 0.99)}
    out["n"] = len(v)
    out["p99_descriptive_only"] = len(v) < 1000        # pre-registered: p99 is descriptive below 1,000 samples
    return out


# ---------------------------------------------------------------------------
# Classification (same rules as the capacity study)
# ---------------------------------------------------------------------------
def kind(e: dict) -> str:
    if e.get("cap_skipped"):
        return "cap_skipped"
    code, st = e.get("error_code"), e.get("http_status")
    if code is None:
        return "ok" if e.get("success") else "incomplete"
    if st == 429 or code in ("ThrottlingException", "TooManyRequestsException", "ServiceQuotaExceededException"):
        return "429"
    if st == 503:
        return "503"
    if st is None:
        return "transport"
    return "other_provider"


def slo_met(e: dict, slo: dict) -> bool:
    if not e.get("success"):
        return False
    return ((e.get("ttft_ms") or 1e18) <= slo["ttft_ms"] and (e.get("tpot_ms") if e.get("tpot_ms") is not None else 0) <= slo["tpot_ms"]
            and (e.get("e2e_ms") or 1e18) <= slo["e2e_ms"])


def phase_summary(events: list[dict], *, duration_s: float, rate: float, slo: dict) -> dict:
    n_sched = int(round(rate * duration_s))
    c = defaultdict(int)
    for e in events:
        c[kind(e)] += 1
    sent = [e for e in events if not e.get("cap_skipped")]
    ok = [e for e in sent if e.get("success")]
    n = len(sent)
    tin = sum(int(e.get("input_tokens") or 0) for e in sent)
    tout = sum(int(e.get("output_tokens") or 0) for e in sent)
    lag = [e.get("dispatch_lag_ms") for e in sent]
    n_slo = sum(slo_met(e, slo) for e in sent)
    return {
        "n_scheduled": n_sched, "n_sent": n, "n_cap_skipped": c["cap_skipped"],
        "offered_rps": n_sched / duration_s, "achieved_rps": n / duration_s,
        "rpm": n / duration_s * 60, "tpm": (tin + tout) / duration_s * 60,
        "n_ok": c["ok"], "n_429": c["429"], "n_503": c["503"], "n_transport": c["transport"],
        "n_other_provider": c["other_provider"], "n_incomplete": c["incomplete"],
        "n_timeout": sum(bool(e.get("timeout")) for e in sent),
        "rate_429": c["429"] / n if n else None, "rate_503": c["503"] / n if n else None,
        "success_rate": c["ok"] / n if n else None,
        "slo_attainment": n_slo / n if n else None, "goodput_rps": n_slo / duration_s,
        "ttft_ms": _pct([e.get("ttft_ms") for e in ok]),
        "ttft_p50_ci": quantile_ci([e.get("ttft_ms") for e in ok], 0.5),
        "ttft_p95_ci": quantile_ci([e.get("ttft_ms") for e in ok], 0.95),
        "tpot_ms": _pct([e.get("tpot_ms") for e in ok]),
        "e2e_ms": _pct([e.get("e2e_ms") for e in ok]),
        "dispatch_lag_ms": _pct(lag),
        "input_tokens_mean": float(np.mean([e["input_tokens"] for e in ok if e.get("input_tokens")])) if ok else None,
        "output_tokens": _pct([e.get("output_tokens") for e in ok]),
        "output_tokens_mean": float(np.mean([e["output_tokens"] for e in ok if e.get("output_tokens") is not None])) if ok else None,
        "max_tokens_stop_share": (sum(e.get("stop_reason") == "max_tokens" for e in ok) / len(ok)) if ok else None,
        "cache_read_tokens": sum(int(e.get("cache_read_tokens") or 0) for e in sent),
        "cache_write_tokens": sum(int(e.get("cache_write_tokens") or 0) for e in sent),
        "outstanding_max": max((e.get("in_flight_at_start") or 0 for e in events), default=0),
        "raw_error_messages": sorted({(e.get("error_code"), (e.get("error_message") or "")[:120]) for e in sent if e.get("error_code")}),
    }


def calendar_fields(ts: float) -> dict:
    """Weekday/weekend in both America/New_York and UTC (P3.0 spans Sunday->Monday: time-of-day and
    day-of-week are confounded and cannot be separated from one day)."""
    u = datetime.fromtimestamp(ts, timezone.utc)
    l = u.astimezone(NY)
    return {"weekday_local": l.strftime("%A"), "weekday_utc": u.strftime("%A"),
            "is_weekend_local": l.weekday() >= 5, "is_weekend_utc": u.weekday() >= 5,
            "utc_offset_local_h": l.utcoffset().total_seconds() / 3600}


def window_summary(events: list[dict], samples: list[dict], meta: dict, cfg: dict) -> dict:
    w = cfg["window"]
    out = {"window": meta.get("window"), "start_ts": meta.get("start_ts")}
    if meta.get("start_ts"):
        st = datetime.fromtimestamp(meta["start_ts"], timezone.utc)
        out["start_utc"] = st.isoformat()
        out["start_local"] = st.astimezone(NY).isoformat()
        out["local_hour"] = st.astimezone(NY).hour + st.astimezone(NY).minute / 60
        out.update(calendar_fields(meta["start_ts"]))
    for ph in PHASES:
        out[ph] = phase_summary([e for e in events if e.get("phase") == ph], duration_s=w[ph]["duration_s"],
                                rate=w[ph]["rate_rps"], slo=cfg["slo"])
    cpu = [s["cpu_cores"] for s in samples if s.get("cpu_cores") is not None]
    out["client"] = {"cpu_cores_mean": float(np.mean(cpu)) if cpu else None, "cpu_cores_max": max(cpu) if cpu else None,
                     "rss_mb_max": max((s.get("rss_mb") or 0 for s in samples), default=None),
                     "fds_max": max((s.get("fds") or 0 for s in samples), default=None),
                     "tcp443_max": max((s.get("tcp443") or 0 for s in samples), default=None),
                     "net_rx_Bps_mean": float(np.mean([s["net_rx_Bps"] for s in samples if s.get("net_rx_Bps") is not None])) if samples else None,
                     "new_connections": meta.get("new_connections"), "dispatcher_start_late_s": meta.get("dispatcher_start_late_s"),
                     "warmup": meta.get("warmup")}
    return out


def calibration_summary(events: list[dict], meta: dict, cfg: dict) -> dict:
    """Freeze rule (pre-registered): input 900-1,100 tokens, output p95 <= 0.8 x max_tokens, no max_tokens stops,
    fixed-rate client gates pass (lag p99 <= 50 ms, 0 transport, 0 cap-skipped, all scheduled sent)."""
    ok = [e for e in events if e.get("success")]
    tin = [e["input_tokens"] for e in ok if e.get("input_tokens")]
    tout = [e["output_tokens"] for e in ok if e.get("output_tokens") is not None]
    fx = [e for e in events if e.get("phase") == "fixed" and not e.get("cap_skipped")]
    lag = [e["dispatch_lag_ms"] for e in fx if e.get("dispatch_lag_ms") is not None]
    mt = cfg["workload"]["max_tokens"]
    res = {"n": len(events), "n_ok": len(ok),
           "input_tokens_mean": float(np.mean(tin)) if tin else None, "input_tokens_range": [min(tin), max(tin)] if tin else None,
           "output_tokens": _pct(tout), "output_tokens_mean": float(np.mean(tout)) if tout else None,
           "max_tokens_stops": sum(e.get("stop_reason") == "max_tokens" for e in ok),
           "fixed_lag_p99_ms": float(np.quantile(lag, 0.99)) if lag else None,
           "fixed_transport": sum(kind(e) == "transport" for e in fx), "cap_skipped": sum(bool(e.get("cap_skipped")) for e in events),
           "errors": sorted({e.get("error_code") for e in events if e.get("error_code")}),
           "ttft_ms": _pct([e.get("ttft_ms") for e in ok]), "tpot_ms": _pct([e.get("tpot_ms") for e in ok])}
    p = []
    if not tin or not 900 <= res["input_tokens_mean"] <= 1100:
        p.append("input tokens outside 900-1,100: adjust padding_sentences")
    if not tout or res["output_tokens"]["p95"] > 0.8 * mt or res["max_tokens_stops"]:
        p.append("output too close to max_tokens: reduce points")
    if res["fixed_lag_p99_ms"] is None or res["fixed_lag_p99_ms"] > 50 or res["fixed_transport"] or res["cap_skipped"]:
        p.append("fixed-rate client gate failed")
    if meta.get("stop_reason") or meta.get("phase_abort"):
        p.append(f"stopped: {meta.get('stop_reason') or meta.get('phase_abort')}")
    res["problems"], res["frozen"] = p, not p
    return res


# ---------------------------------------------------------------------------
# Temporal statistics (pure; tested)
# ---------------------------------------------------------------------------
def homogeneity_test(groups: list[list[float]], *, stat=np.median, n_resamples: int = 5000, seed: int = 0) -> dict:
    """H0: every window draws from one common distribution (no temporal variation).
    Statistic: variance across windows of the per-window statistic. Null: windows re-drawn (same sizes)
    from the pooled requests. Valid under H0 because windows are exchangeable when nothing varies in time."""
    g = [np.asarray(x, float) for x in groups if len(x)]
    obs_vals = np.array([stat(x) for x in g])
    obs = float(np.var(obs_vals, ddof=1))
    pool = np.concatenate(g)
    sizes = [len(x) for x in g]
    rng = np.random.default_rng(seed)
    null = np.empty(n_resamples)
    for b in range(n_resamples):
        null[b] = np.var([stat(rng.choice(pool, n, replace=False if n <= len(pool) else True)) for n in sizes], ddof=1)
    return {"var_obs": obs, "var_null_mean": float(null.mean()), "ratio": obs / float(null.mean()) if null.mean() > 0 else None,
            "p": float((1 + (null >= obs).sum()) / (1 + n_resamples)), "n_windows": len(g)}


def icc_oneway(groups: list[list[float]]) -> float | None:
    g = [np.asarray(x, float) for x in groups if len(x) > 1]
    k = len(g)
    if k < 2:
        return None
    N = sum(len(x) for x in g)
    gm = np.concatenate(g).mean()
    msb = sum(len(x) * (x.mean() - gm) ** 2 for x in g) / (k - 1)
    msw = sum(((x - x.mean()) ** 2).sum() for x in g) / (N - k)
    n0 = (N - sum(len(x) ** 2 for x in g) / N) / (k - 1)
    den = msb + (n0 - 1) * msw
    return float((msb - msw) / den) if den > 0 else None


def icc_ci(groups, *, n_boot: int = 2000, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    g = [list(x) for x in groups if len(x) > 1]
    est = icc_oneway(g)
    bs = [icc_oneway([g[i] for i in rng.integers(0, len(g), len(g))]) for _ in range(n_boot)]
    bs = [b for b in bs if b is not None]
    return {"icc": est, "ci95": (float(np.quantile(bs, 0.025)), float(np.quantile(bs, 0.975))) if bs else None}


def acf(x, max_lag: int = 12) -> dict:
    x = np.asarray(x, float)
    x = x - x.mean()
    n = len(x)
    d = (x * x).sum()
    r = [float((x[:-k] * x[k:]).sum() / d) if d > 0 and k < n else None for k in range(1, max_lag + 1)]
    q = n * (n + 2) * sum((rk**2) / (n - k) for k, rk in enumerate(r, 1) if rk is not None)
    return {"acf": r, "band95": 1.96 / math.sqrt(n), "ljung_box_q": q, "ljung_box_df": max_lag,
            "ljung_box_p": chi2_sf(q, max_lag)}


def chi2_sf(x: float, k: int) -> float:
    """Upper tail of chi-square(k) via the regularized lower incomplete gamma series."""
    a, z = k / 2.0, x / 2.0
    if z <= 0:
        return 1.0
    term = s = 1.0 / a
    n = 1
    while abs(term) > 1e-14 * abs(s) and n < 10000:
        term *= z / (a + n)
        s += term
        n += 1
    lower = math.exp(-z + a * math.log(z) - math.lgamma(a)) * s
    return max(0.0, min(1.0, 1.0 - lower))


def circular_shift_p(labels_or_y, x, stat) -> dict:
    """p-value of stat(x, y) against all circular shifts of y (keeps autocorrelation of both series)."""
    y = list(labels_or_y)
    n = len(y)
    obs = stat(x, y)
    vals = [stat(x, y[k:] + y[:k]) for k in range(n)]
    return {"stat": obs, "p": float(np.mean([abs(v) >= abs(obs) - 1e-12 for v in vals])), "n_shifts": n}


def spearman(a, b) -> float | None:
    a, b = np.asarray(a, float), np.asarray(b, float)
    m = ~(np.isnan(a) | np.isnan(b))
    if m.sum() < 3 or np.ptp(a[m]) == 0 or np.ptp(b[m]) == 0:
        return None                                   # undefined for a constant series
    return float(np.corrcoef(_rank(a[m]), _rank(b[m]))[0, 1])


def _rank(x: np.ndarray) -> np.ndarray:
    """Ranks with ties averaged (as in Spearman's definition)."""
    o = np.argsort(x, kind="mergesort")
    r = np.empty(len(x))
    r[o] = np.arange(len(x), dtype=float)
    for v in np.unique(x):
        idx = x == v
        if idx.sum() > 1:
            r[idx] = r[idx].mean()
    return r


def day_night(local_hours: list[float], day=(9.0, 21.0)) -> list[int]:
    """1 = daytime (09:00-20:59 America/New_York, pre-registered), 0 = night."""
    return [1 if day[0] <= h < day[1] else 0 for h in local_hours]


def mann_whitney_p(a, b) -> float:
    """Two-sided Mann-Whitney U, normal approximation with tie correction (naive per-request benchmark test)."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    n1, n2 = len(a), len(b)
    allv = np.concatenate([a, b])
    order = np.argsort(allv, kind="mergesort")
    ranks = np.empty(len(allv))
    sv = allv[order]
    i = 0
    while i < len(sv):
        j = i
        while j + 1 < len(sv) and sv[j + 1] == sv[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2 + 1
        i = j + 1
    u = ranks[:n1].sum() - n1 * (n1 + 1) / 2
    _, cnt = np.unique(allv, return_counts=True)
    tie = (cnt**3 - cnt).sum() / ((n1 + n2) * (n1 + n2 - 1)) if n1 + n2 > 1 else 0
    sd = math.sqrt(n1 * n2 / 12 * ((n1 + n2 + 1) - tie))
    z = (u - n1 * n2 / 2) / sd if sd > 0 else 0.0
    return math.erfc(abs(z) / math.sqrt(2))


def boot_log_median(x, *, n_boot: int = 1000, rng=None) -> np.ndarray:
    """Bootstrap distribution of log(median(x)) (requests resampled within one window)."""
    x = np.asarray(x, float)
    rng = rng or np.random.default_rng(0)
    return np.log(np.median(x[rng.integers(0, len(x), (n_boot, len(x)))], axis=1))


DETECTORS = {
    "N1": "naive: Mann-Whitney on per-request fixed-phase TTFT, alpha 0.05 (common benchmark practice)",
    "N2": "naive: |change of fixed-phase median TTFT| > 5%",
    "N3": "naive, uncertainty-aware: 95% bootstrap CI of log(median_j / median_i) excludes 0",
    "C1": "baseline-calibrated: |change of (fixed median / same-window baseline median)| > 5%",
    "C2": "baseline-calibrated, uncertainty-aware: 95% bootstrap CI of the difference-in-differences "
          "[log(fixed_j/base_j) - log(fixed_i/base_i)] excludes 0",
}


def aa_regressions(fixed: list[list[float]], base: list[list[float]], *, alpha: float = 0.05, thr: float = 0.05,
                   inject: float = 0.0, n_boot: int = 1000, seed: int = 0, _boot: dict | None = None) -> dict:
    """RQ3/RQ4. Every window pair (i < j) is an A/A comparison of one unchanged configuration; any flag is false.
    inject > 0 multiplies window j's fixed-phase TTFT by (1 + inject): a synthetic regression added to real
    data to measure detection power (labelled as such in every output)."""
    k = len(fixed)
    rng = np.random.default_rng(seed)
    bf = _boot["fixed"] if _boot else [boot_log_median(x, n_boot=n_boot, rng=rng) for x in fixed]
    bb = _boot["base"] if _boot else [boot_log_median(x, n_boot=n_boot, rng=rng) for x in base]
    li = math.log(1 + inject)
    fl = defaultdict(list)
    lags = defaultdict(lambda: defaultdict(list))
    q = (alpha / 2, 1 - alpha / 2)
    for i in range(k):
        for j in range(i + 1, k):
            fi, fj = np.asarray(fixed[i], float), np.asarray(fixed[j], float) * (1 + inject)
            mi, mj = float(np.median(fi)), float(np.median(fj))
            bi, bj = float(np.median(base[i])), float(np.median(base[j]))
            n3 = np.quantile(bf[j] + li - bf[i], q)
            c2 = np.quantile((bf[j] + li - bb[j]) - (bf[i] - bb[i]), q)
            d = {"N1": mann_whitney_p(fi, fj) < alpha,
                 "N2": abs(mj / mi - 1) > thr,
                 "N3": bool(n3[0] > 0 or n3[1] < 0),
                 "C1": abs((mj / bj) / (mi / bi) - 1) > thr,
                 "C2": bool(c2[0] > 0 or c2[1] < 0)}
            g = "adjacent (30 min)" if j - i == 1 else ("12 h or more" if j - i >= 24 else "1-11.5 h")
            for n, v in d.items():
                fl[n].append(v)
                lags[n][g].append(v)
    return {"n_pairs": k * (k - 1) // 2, "inject": inject, "injected_is_synthetic": inject > 0, "detectors": DETECTORS,
            "rate": {n: float(np.mean(v)) for n, v in fl.items()},
            "rate_by_lag": {n: {g: float(np.mean(v)) for g, v in d.items()} for n, d in lags.items()}}


def reversal_probability(fixed_p50: list[float], effect: float) -> float:
    """Share of window pairs in which a true `effect` improvement (B faster by `effect`) would be measured as
    B slower, if A and B were benchmarked in those two different windows (A/A noise taken from real windows)."""
    r = [fixed_p50[j] / fixed_p50[i] for i in range(len(fixed_p50)) for j in range(len(fixed_p50)) if i != j]
    return float(np.mean([(1 - effect) * x > 1 for x in r])) if r else None


# ---------------------------------------------------------------------------
# Campaign analysis
# ---------------------------------------------------------------------------
def load_run(run: Path) -> tuple[list[dict], dict[int, list[dict]]]:
    rows = [json.loads(x) for x in (run / "windows.jsonl").open()] if (run / "windows.jsonl").exists() else []
    ev = {}
    for r in rows:
        p = run / "windows" / f"w{r['window']:02d}.requests.jsonl"
        if r["status"] == "completed" and p.exists():
            ev[r["window"]] = [json.loads(x) for x in p.open()]
    return rows, ev


def analyze(rows: list[dict], events: dict[int, list[dict]], cfg: dict) -> dict:
    done = sorted(r["window"] for r in rows if r["status"] == "completed" and r["window"] in events)
    summ = {r["window"]: r["summary"] for r in rows if r["window"] in done}
    ttft = {ph: [[e["ttft_ms"] for e in events[i] if e.get("phase") == ph and e.get("success")] for i in done] for ph in PHASES}
    med = {ph: [float(np.median(x)) if x else float("nan") for x in ttft[ph]] for ph in PHASES}
    hours = [summ[i]["local_hour"] for i in done]
    dn = day_night(hours)
    out = {"windows": {"scheduled": cfg["window"]["count"], "completed": len(done),
                       "missed": sum(r["status"] == "missed" for r in rows),
                       "aborted": sum(r["status"] == "aborted" for r in rows), "crashed": sum(r["status"] == "crashed" for r in rows)}}
    if len(done) < 6:
        out["note"] = "fewer than 6 completed windows: temporal analyses not run"
        return out
    log = {ph: [list(np.log(x)) for x in ttft[ph]] for ph in PHASES}
    out["RQ1"] = {ph: {"homogeneity_median_ttft": homogeneity_test(ttft[ph]), "icc_log_ttft": icc_ci(log[ph]),
                       "window_median_ttft": {"min": float(np.nanmin(med[ph])), "max": float(np.nanmax(med[ph])),
                                              "cv": float(np.nanstd(med[ph], ddof=1) / np.nanmean(med[ph]))},
                       "acf_window_median": acf(med[ph]),
                       "day_minus_night_ms": circular_shift_p(dn, med[ph], lambda x, y: (np.mean([a for a, l in zip(x, y) if l]) - np.mean([a for a, l in zip(x, y) if not l])) if 0 < sum(y) < len(y) else 0.0)}
                  for ph in PHASES}
    for ph in PHASES:
        tp = [[e["tpot_ms"] for e in events[i] if e.get("phase") == ph and e.get("success") and e.get("tpot_ms") is not None] for i in done]
        out["RQ1"][ph]["homogeneity_median_tpot"] = homogeneity_test(tp)
    att = [summ[i]["fixed"]["slo_attainment"] for i in done]
    gp = [summ[i]["fixed"]["goodput_rps"] for i in done]
    slo_groups = [[float(slo_met(e, cfg["slo"])) for e in events[i] if e.get("phase") == "fixed" and not e.get("cap_skipped")] for i in done]
    out["RQ2"] = {"slo_attainment": {"min": min(att), "max": max(att), "mean": float(np.mean(att))},
                  "goodput_rps": {"min": min(gp), "max": max(gp)},
                  "homogeneity_slo_attainment": homogeneity_test(slo_groups, stat=np.mean),
                  "errors": {"windows_with_429": sum(summ[i]["fixed"]["n_429"] + summ[i]["baseline"]["n_429"] > 0 for i in done),
                             "windows_with_503": sum(summ[i]["fixed"]["n_503"] + summ[i]["baseline"]["n_503"] > 0 for i in done),
                             "total_429": sum(summ[i]["fixed"]["n_429"] + summ[i]["baseline"]["n_429"] for i in done),
                             "total_503": sum(summ[i]["fixed"]["n_503"] + summ[i]["baseline"]["n_503"] for i in done)},
                  "note": "observable SLO-constrained capacity at one fixed rate; capacity sweeps are P3.2"}
    fx, bs = ttft["fixed"], ttft["baseline"]
    rng = np.random.default_rng(0)
    boot = {"fixed": [boot_log_median(x, rng=rng) for x in fx], "base": [boot_log_median(x, rng=rng) for x in bs]}
    out["RQ3_RQ4"] = {"aa": aa_regressions(fx, bs, _boot=boot),
                      "power": {str(d): aa_regressions(fx, bs, inject=d, _boot=boot) for d in (0.05, 0.10, 0.20)},
                      "reversal_probability": {str(d): reversal_probability(med["fixed"], d) for d in (0.02, 0.05, 0.10)}}
    out["baseline_vs_fixed"] = circular_shift_p(med["baseline"], med["fixed"], lambda x, y: spearman(x, y) or 0.0)
    conf = {"output_tokens_mean": [summ[i]["fixed"]["output_tokens_mean"] for i in done],
            "cache_tokens": [summ[i]["fixed"]["cache_read_tokens"] + summ[i]["fixed"]["cache_write_tokens"] for i in done],
            "client_cpu_mean": [summ[i]["client"]["cpu_cores_mean"] or 0.0 for i in done],
            "dispatch_lag_p99": [summ[i]["fixed"]["dispatch_lag_ms"]["p99"] or 0.0 for i in done]}
    out["confounders"] = {k: (circular_shift_p(v, med["fixed"], lambda x, y: spearman(x, y) or 0.0) if spearman(v, med["fixed"]) is not None
                              else {"stat": None, "note": "constant across windows: not applicable"}) for k, v in conf.items()}
    errs = [summ[i]["fixed"]["n_429"] + summ[i]["fixed"]["n_503"] + summ[i]["baseline"]["n_429"] + summ[i]["baseline"]["n_503"] for i in done]
    out["error_clustering"] = {"per_window": errs, "dispersion_index": (float(np.var(errs, ddof=1) / np.mean(errs)) if np.mean(errs) > 0 else None)}
    # raw vs baseline-adjusted (log fixed median - log baseline median of the same window)
    adj = [float(np.log(f) - np.log(b)) if f > 0 and b > 0 else float("nan") for f, b in zip(med["fixed"], med["baseline"])]
    def _desc(v):
        v = np.asarray(v, float)
        v = v[np.isfinite(v)]
        return {"min": float(v.min()), "max": float(v.max()), "sd": float(v.std(ddof=1)), "acf": acf(list(v)),
                "day_minus_night": circular_shift_p(dn[:len(v)], list(v), lambda x, y: (np.mean([a for a, l in zip(x, y) if l]) - np.mean([a for a, l in zip(x, y) if not l])) if 0 < sum(y) < len(y) else 0.0)}
    out["raw_vs_adjusted"] = {"raw_log_fixed_median": _desc(np.log(med["fixed"])), "adjusted_log_ratio": _desc(adj),
                              "note": "adjusted = log(fixed median) - log(baseline median); both reported, neither preferred a priori"}
    wk = [summ[i].get("weekday_local") for i in done]
    out["calendar"] = {"weekday_local_counts": {d: wk.count(d) for d in sorted(set(wk), key=str)},
                       "day_night_by_weekday": {f"{d}|{'day' if x else 'night'}": sum(1 for a, b in zip(wk, dn) if a == d and b == x)
                                                for d in sorted(set(wk), key=str) for x in (0, 1)},
                       "note": "time-of-day and day-of-week (Sunday->Monday) are confounded in a single 24 h run; no causal or periodic claim"}
    out["series"] = {"window": done, "weekday_local": wk, "adjusted_log_ratio": adj, "local_hour": hours, "day": dn, "median_ttft": med,
                     "start_utc": [summ[i]["start_utc"] for i in done]}
    return out


def account_traffic(run: Path, rows: list[dict], events: dict[int, list[dict]]) -> dict:
    """POST HOC (protocol deviation, not pre-registered): other Bedrock traffic in the account during each
    window [S, S+12 min), from the CloudWatch fetch (account total minus this model's inference profile)."""
    oth, tok, med, win = [], [], [], []
    for r in rows:
        i, S = r["window"], r["start_ts"]
        p = run / "cloudwatch" / f"w{i:02d}.json"
        if r["status"] != "completed" or i not in events or not p.exists():
            continue
        cw = json.loads(p.read_text())
        def g(lab):
            return sum(x["value"] for x in cw if x["label"] == lab and S <= datetime.fromisoformat(x["ts"]).timestamp() < S + 720)
        oth.append(g("account_Invocations") - g("profile_Invocations"))
        tok.append(g("account_InputTokenCount") + g("account_OutputTokenCount") - g("profile_InputTokenCount") - g("profile_OutputTokenCount"))
        med.append(float(np.median([e["ttft_ms"] for e in events[i] if e.get("phase") == "fixed" and e.get("success")])))
        win.append(i)
    with_o = [m for m, o in zip(med, oth) if o > 0]
    without = [m for m, o in zip(med, oth) if o == 0]
    return {"post_hoc": True, "windows": win, "other_invocations": oth, "other_tokens": tok,
            "n_windows_with_other": len(with_o), "other_tokens_total": float(sum(tok)),
            "fixed_median_ttft_with_other": float(np.median(with_o)) if with_o else None,
            "fixed_median_ttft_without_other": float(np.median(without)) if without else None,
            "spearman_other_vs_fixed_median": circular_shift_p(oth, med, lambda x, y: spearman(x, y) or 0.0) if spearman(oth, med) is not None else None}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    from p3.workload import load_config

    cfg = load_config()
    run = Path(argv[0]) if argv else paths.RUNS_DIR / cfg["campaign"]
    rows, ev = load_run(run)
    res = analyze(rows, ev, cfg)
    res["account_other_traffic_post_hoc"] = account_traffic(run, rows, ev)
    paths.SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
    out = paths.SUMMARIES_DIR / "p3_0_analysis.json"
    out.write_text(json.dumps(res, indent=1, default=str))
    print(out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
