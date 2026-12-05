"""E1 analysis: per-run metrics, aggregates, paired differences, conclusion, plots.

Statistics are over runs (one value per run). Paired differences pair each
treatment with E1-A in the same (sweep, level, repetition) block, which
shares the arrival schedule and prompt sequence.
"""

from __future__ import annotations

import json
import math
import os
import random
import zlib
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

T_975 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228}


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    idx = min(len(v) - 1, max(0, math.ceil(q * len(v)) - 1))
    return v[idx]


def summarize_run(events: list[dict], *, warmup_s: float, duration_s: float) -> dict:
    """Metrics over [warmup_s, duration_s) of scheduled time."""
    win = [e for e in events if warmup_s <= e.get("scheduled_t", e.get("t", 0.0)) < duration_s]
    minutes = max((duration_s - warmup_s) / 60.0, 1e-9)
    n = len(win)
    ok = [e for e in win if e.get("success")]
    thr = [e for e in win if e.get("throttled")]
    ttfts = [e["ttft_ms"] for e in ok if e.get("ttft_ms") is not None]
    e2e = [e["e2e_ms"] for e in ok if e.get("e2e_ms") is not None]
    outs = [e["output_tokens"] for e in ok]
    ins = [e["input_tokens"] for e in ok]
    res = [e["nominal_reservation"] for e in win if e.get("nominal_reservation") is not None]
    cons = [e["estimated_consumption"] for e in ok]
    lag = [e.get("dispatch_lag_ms", 0.0) for e in win]
    stops: dict[str, int] = defaultdict(int)
    for e in ok:
        stops[e.get("stop_reason") or "none"] += 1
    other_err = [e for e in win if e.get("error_code") and not e.get("throttled")]
    return {
        "requests": n,
        "offered_rpm": n / minutes,
        "successful_request_rate": len(ok) / n if n else None,
        "provider_429_rate": len(thr) / n if n else None,
        "other_error_rate": len(other_err) / n if n else None,
        "daily_quota_events": sum(1 for e in win if e.get("daily_quota_exhausted")),
        "p50_ttft_ms": _pct(ttfts, 0.50),
        "p95_ttft_ms": _pct(ttfts, 0.95),
        "p99_ttft_ms": _pct(ttfts, 0.99),
        "p99_e2e_ms": _pct(e2e, 0.99),
        "mean_input_tokens": mean(ins) if ins else None,
        "mean_output_tokens": mean(outs) if outs else None,
        "sd_output_tokens": stdev(outs) if len(outs) > 1 else None,
        "truncation_rate": (stops.get("max_tokens", 0) / len(ok)) if ok else None,
        "stop_reasons": dict(stops),
        "mean_nominal_reservation": mean(res) if res else None,
        "mean_estimated_consumption": mean(cons) if cons else None,
        "reservation_to_consumption_ratio": (mean(res) / mean(cons)) if res and cons else None,
        "reservation_minus_consumption": (mean(res) - mean(cons)) if res and cons else None,
        "offered_reserved_tpm": sum(res) / minutes if res else 0.0,
        "actual_tpm": sum(cons) / minutes if cons else 0.0,
        "max_retry_count": max((e.get("retry_count") or 0 for e in win), default=0),
        "dispatch_lag_p99_ms": _pct(lag, 0.99),
    }


def validity(run_summaries: dict[str, dict], cfg: dict) -> dict:
    """Comparability checks for one block (treatment -> summary)."""
    v = cfg["validity"]
    flags = []
    ref = run_summaries.get("E1-A", {})
    for name, s in run_summaries.items():
        if s.get("truncation_rate") is not None and s["truncation_rate"] > v["max_truncation_rate"]:
            flags.append(f"{name}: truncation {s['truncation_rate']:.3f} > {v['max_truncation_rate']}")
        if s.get("mean_output_tokens") is not None and ref.get("mean_output_tokens") is not None:
            gap = abs(s["mean_output_tokens"] - ref["mean_output_tokens"])
            if gap > v["max_output_mean_gap_tokens"]:
                flags.append(f"{name}: output mean differs from E1-A by {gap:.1f} tokens")
        if (s.get("dispatch_lag_p99_ms") or 0) > v["max_dispatch_lag_p99_ms"]:
            flags.append(f"{name}: dispatch lag p99 {s['dispatch_lag_p99_ms']:.0f} ms (client could not keep the schedule)")
        if s.get("max_retry_count"):
            flags.append(f"{name}: SDK retries observed ({s['max_retry_count']})")
    return {"valid": not flags, "flags": flags}


def regime_of(summary: dict, quota_tpm: float, sensitivity: dict, latency_s: float | None = None) -> str:
    """Measured operating regime for a run (same rule as the feasibility table)."""
    res = summary.get("offered_reserved_tpm") or 0.0
    cons = summary.get("actual_tpm") or 0.0
    w, b = sensitivity["window_test"], sensitivity["bucket_test"]
    if res / quota_tpm >= w["min_reserved_to_quota"] and cons / quota_tpm <= w["max_consumed_to_quota"]:
        return "window-discriminating"
    if latency_s is None and summary.get("p99_e2e_ms"):
        latency_s = (summary.get("p99_e2e_ms") or 0) / 1000.0
    gap = (summary.get("offered_rpm") or 0) / 60.0 * (latency_s or 0) * (summary.get("reservation_minus_consumption") or 0)
    if cons / quota_tpm >= b["min_consumed_to_quota"] and gap / quota_tpm >= b["min_outstanding_gap_to_quota"]:
        return "bucket-discriminating"
    return "not-sensitive"


def paired(values_a: list[float], values_b: list[float], *, seed: int = 0, n_boot: int = 2000) -> dict:
    """Difference b - a paired by repetition: mean, sample SD, t and bootstrap 95% CIs."""
    diffs = [b - a for a, b in zip(values_a, values_b) if a is not None and b is not None]
    n = len(diffs)
    if n == 0:
        return {"n": 0}
    m = mean(diffs)
    sd = stdev(diffs) if n > 1 else None
    out = {"n": n, "mean_diff": m, "sd_diff": sd, "diffs": diffs}
    if sd is not None:
        half = T_975.get(n - 1, 1.96) * sd / math.sqrt(n)
        out["t_ci95"] = (m - half, m + half)
    rng = random.Random(seed)
    boots = sorted(mean(rng.choice(diffs) for _ in range(n)) for _ in range(n_boot))
    out["boot_ci95"] = (boots[int(0.025 * n_boot)], boots[int(0.975 * n_boot) - 1])
    return out


def aggregate(runs: list[dict]) -> dict:
    """runs: [{sweep, level, treatment, rep, summary}] -> grouped mean/SD/per-run values."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in runs:
        groups[(r["sweep"], r["level"], r["treatment"])].append(r)
    keys = ("provider_429_rate", "successful_request_rate", "p50_ttft_ms", "p95_ttft_ms", "p99_ttft_ms",
            "actual_tpm", "offered_reserved_tpm", "offered_rpm", "mean_output_tokens", "truncation_rate",
            "reservation_to_consumption_ratio", "reservation_minus_consumption", "mean_nominal_reservation",
            "mean_estimated_consumption")
    out: dict = {}
    for (sweep, level, t), rs in sorted(groups.items()):
        block = {}
        for k in keys:
            vals = [r["summary"].get(k) for r in sorted(rs, key=lambda x: x["rep"])]
            vals_f = [v for v in vals if v is not None]
            block[k] = {"mean": mean(vals_f) if vals_f else None, "sd": stdev(vals_f) if len(vals_f) > 1 else None,
                        "per_run": vals}
        out.setdefault(sweep, {}).setdefault(level, {})[t] = block
    return out


def paired_vs_a(runs: list[dict], metrics=("provider_429_rate", "p99_ttft_ms", "actual_tpm")) -> dict:
    idx = {(r["sweep"], r["level"], r["treatment"], r["rep"]): r["summary"] for r in runs}
    out: dict = {}
    for sweep, level in sorted({(r["sweep"], r["level"]) for r in runs}):
        reps = sorted({r["rep"] for r in runs if r["sweep"] == sweep and r["level"] == level})
        for t in sorted({r["treatment"] for r in runs if r["sweep"] == sweep and r["level"] == level} - {"E1-A"}):
            for m in metrics:
                a = [(idx.get((sweep, level, "E1-A", k)) or {}).get(m) for k in reps]
                b = [(idx.get((sweep, level, t, k)) or {}).get(m) for k in reps]
                out.setdefault(sweep, {}).setdefault(level, {}).setdefault(t, {})[m] = paired(a, b, seed=zlib.crc32(f'{sweep}|{level}|{t}|{m}'.encode()))
    return out


def conclude(runs: list[dict], paired_out: dict, *, quota_tpm: float, sensitivity: dict, validity_flags: list[str]) -> dict:
    """Pre-declared E1 classification (docs/RESERVATION_EXPERIMENT_PROTOCOL.md §7)."""
    regimes = defaultdict(set)
    for r in runs:
        regimes[(r["sweep"], r["level"])].add(regime_of(r["summary"], quota_tpm, sensitivity))
    sensitive = {k for k, v in regimes.items() if v - {"not-sensitive"}}
    if validity_flags:
        return {"label": "INVALID", "reason": "comparability checks failed", "flags": validity_flags,
                "sensitive_levels": sorted(map(str, sensitive))}
    if not sensitive:
        return {"label": "INCONCLUSIVE", "reason": "no load level reached a reservation-sensitive regime",
                "sensitive_levels": []}
    effects = []
    for sweep, level in sensitive:
        for t, ms in paired_out.get(sweep, {}).get(level, {}).items():
            p = ms.get("provider_429_rate", {})
            ci = p.get("t_ci95")
            if ci and ci[0] > 0:
                effects.append(f"{sweep}/{level}/{t}: 429 rate +{p['mean_diff']:.3f} (95% CI {ci[0]:.3f}..{ci[1]:.3f})")
    if effects:
        return {"label": "RESERVATION_EFFECT_DETECTED", "effects": effects, "sensitive_levels": sorted(map(str, sensitive))}
    return {"label": "NO_EFFECT_DETECTED_AT_SENSITIVE_LEVELS", "sensitive_levels": sorted(map(str, sensitive))}


# ---------------------------------------------------------------------------
# Plots 1-4
# ---------------------------------------------------------------------------
def make_plots(agg: dict, runs_events: list[list[dict]], out_dir: Path, *, title_suffix: str = "") -> list[Path]:
    os.environ.setdefault("MPLCONFIGDIR", str(out_dir / ".mplconfig"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    specs = [
        ("provider_429_rate", "Provider 429 rate", "e1_plot1_max_tokens_vs_429.png"),
        ("actual_tpm", "Actual token consumption (TPM)", "e1_plot2_max_tokens_vs_consumption.png"),
        ("p99_ttft_ms", "P99 TTFT (ms)", "e1_plot3_max_tokens_vs_p99_ttft.png"),
    ]
    mt_of = {"E1-A": 128, "E1-B": 512, "E1-C": 1024, "E1-D": 4096}
    for metric, label, fname in specs:
        fig, ax = plt.subplots(figsize=(6.4, 4))
        for sweep, levels in agg.items():
            for level, block in levels.items():
                ts = sorted(block, key=lambda t: mt_of.get(t, 0))
                xs = [mt_of.get(t, 0) for t in ts]
                ys = [block[t][metric]["mean"] or 0.0 for t in ts]
                es = [block[t][metric]["sd"] or 0.0 for t in ts]
                ax.errorbar(xs, ys, yerr=es, marker="o", capsize=3, label=f"{sweep} {level}")
        ax.set_xscale("log", base=2)
        ax.set_xticks(list(mt_of.values()))
        ax.set_xticklabels([str(v) for v in mt_of.values()])
        ax.set_xlabel("max_tokens")
        ax.set_ylabel(label)
        ax.set_title(f"{label} vs max_tokens{title_suffix}", fontsize=10)
        ax.grid(alpha=0.25)
        ax.legend(fontsize=7, frameon=False)
        fig.tight_layout()
        p = out_dir / fname
        fig.savefig(p, dpi=140)
        plt.close(fig)
        written.append(p)
    fig, ax = plt.subplots(figsize=(5.4, 5))
    xs, ys = [], []
    for events in runs_events:
        for e in events:
            if e.get("success"):
                xs.append(e["nominal_reservation"])
                ys.append(e["estimated_consumption"])
    ax.scatter(xs, ys, s=4, alpha=0.3)
    hi = max(xs + ys + [1])
    ax.plot([0, hi], [0, hi], color="#999", lw=1, ls="--", label="consumption = reservation")
    ax.set_xlabel("nominal initial reservation (input + max_tokens)")
    ax.set_ylabel("estimated final consumption")
    ax.set_title(f"Reservation vs final consumption{title_suffix}", fontsize=10)
    ax.legend(fontsize=7, frameon=False)
    ax.grid(alpha=0.25)
    fig.tight_layout()
    p = out_dir / "e1_plot4_reservation_vs_consumption.png"
    fig.savefig(p, dpi=140)
    plt.close(fig)
    written.append(p)
    return written


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
