"""Figures 1-8 for P3.0.

    python -m p3.figures                 # real data -> experiments/plots/p3_0_fig{1..8}_*.png
    python -m p3.figures --synthetic     # validation set -> experiments/plots/synthetic/ (titles say SYNTHETIC)

One y-axis per chart; baseline = light blue, fixed-load = dark blue (ordinal: load), errors = orange/aqua
(categorical, fixed order); time axis in America/New_York with night shaded grey.
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from p3 import paths
from p3.analysis import NY, day_night

INK, INK2, GRID, NIGHT = "#191919", "#666666", "#e6e6e6", "#f2f2f2"
BASE, FIXED = "#84b9f3", "#0f4a96"
CAT = ["#257de0", "#f47230", "#00b894"]


def _plt(out: Path):
    os.environ.setdefault("MPLCONFIGDIR", str(paths.PLOTS_DIR / ".mplconfig"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 9, "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2,
                         "ytick.color": INK2, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
                         "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
                         "savefig.dpi": 200, "savefig.bbox": "tight", "axes.axisbelow": True})
    return plt, mdates


def _times(rows):
    return [datetime.fromtimestamp(r["summary"]["start_ts"], timezone.utc).astimezone(NY) for r in rows]


def _shade_night(ax, t):
    hrs = [x.hour + x.minute / 60 for x in t]
    dn = day_night(hrs)
    for x, d in zip(t, dn):
        if not d:
            ax.axvspan(x, x + (t[1] - t[0] if len(t) > 1 else x - x), color=NIGHT, zorder=0, lw=0)


def _fmt(ax, mdates):
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=NY))
    ax.set_xlabel("window start (America/New_York; grey = 21:00-09:00)")


def _title(ax, s, syn):
    ax.set_title(("SYNTHETIC (validation, not measurements): " if syn else "") + s, loc="left", fontsize=9, color=INK)


def _save(fig, plt, out: Path, name: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / name
    fig.savefig(p)
    plt.close(fig)
    return p


def _series(rows, ph, key, q):
    return [r["summary"][ph][key][q] for r in rows]


def fig1_ttft(rows, out, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, ax = plt.subplots(figsize=(7.2, 3.4))
    _shade_night(ax, t)
    for ph, col, lab in (("baseline", BASE, "baseline probe, 0.2 RPS"), ("fixed", FIXED, "fixed load")):
        p50 = _series(rows, ph, "ttft_ms", "p50")
        lo = [r["summary"][ph]["ttft_p50_ci"]["lo"] for r in rows]
        hi = [r["summary"][ph]["ttft_p50_ci"]["hi"] for r in rows]
        ax.fill_between(t, lo, hi, color=col, alpha=0.18, lw=0)
        ax.plot(t, p50, color=col, lw=2, marker="o", ms=3, label=f"{lab}: median (95% CI band)")
        ax.plot(t, _series(rows, ph, "ttft_ms", "p95"), color=col, lw=1, ls="--", label=f"{lab}: p95")
    ax.set_ylabel("time to first token (ms)")
    ax.set_ylim(0, ax.get_ylim()[1] * 1.22)            # headroom so the legend does not cover the p95 lines
    _fmt(ax, md)
    ax.legend(fontsize=7, ncol=2, loc="upper left")
    _title(ax, "Fig. 1  TTFT per 30-min window over 24 h", syn)
    return _save(fig, plt, out, "p3_0_fig1_ttft_timeseries.png")


def fig2_tpot_e2e(rows, out, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(7.2, 4.8), sharex=True)
    for ax, key, lab in ((a1, "tpot_ms", "time per output token (ms)"), (a2, "e2e_ms", "end-to-end latency (ms)")):
        _shade_night(ax, t)
        for ph, col in (("baseline", BASE), ("fixed", FIXED)):
            ax.plot(t, _series(rows, ph, key, "p50"), color=col, lw=2, marker="o", ms=3, label=f"{ph} median")
            ax.plot(t, _series(rows, ph, key, "p95"), color=col, lw=1, ls="--", label=f"{ph} p95")
        ax.set_ylabel(lab)
        ax.set_ylim(0, ax.get_ylim()[1] * 1.2)
    a1.legend(fontsize=7, ncol=4, loc="upper left")
    _fmt(a2, md)
    _title(a1, "Fig. 2  TPOT and end-to-end latency per window", syn)
    return _save(fig, plt, out, "p3_0_fig2_tpot_e2e.png")


def fig3_errors(rows, out, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, ax = plt.subplots(figsize=(7.2, 3.0))
    _shade_night(ax, t)
    w = (t[1] - t[0]) * 0.4 if len(t) > 1 else None
    r429 = [100 * ((r["summary"]["fixed"]["n_429"] + r["summary"]["baseline"]["n_429"]) /
                   max(1, r["summary"]["fixed"]["n_sent"] + r["summary"]["baseline"]["n_sent"])) for r in rows]
    r503 = [100 * ((r["summary"]["fixed"]["n_503"] + r["summary"]["baseline"]["n_503"]) /
                   max(1, r["summary"]["fixed"]["n_sent"] + r["summary"]["baseline"]["n_sent"])) for r in rows]
    ax.bar([x - w / 2 for x in t], r429, width=w, color=CAT[1], label="HTTP 429", edgecolor="white", linewidth=1)
    ax.bar([x + w / 2 for x in t], r503, width=w, color=CAT[2], label="HTTP 503", edgecolor="white", linewidth=1)
    ax.set_ylabel("share of requests in window (%)")
    ax.set_ylim(0, max(1.0, max(r429 + r503) * 1.2))
    _fmt(ax, md)
    ax.legend(fontsize=7)
    tot = sum(r["summary"]["fixed"]["n_429"] + r["summary"]["fixed"]["n_503"] + r["summary"]["baseline"]["n_429"]
              + r["summary"]["baseline"]["n_503"] for r in rows)
    _title(ax, f"Fig. 3  HTTP 429 and 503 per window ({tot} in total)", syn)
    return _save(fig, plt, out, "p3_0_fig3_errors.png")


def fig4_goodput(rows, out, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, ax = plt.subplots(figsize=(7.2, 3.0))
    _shade_night(ax, t)
    ax.plot(t, [100 * r["summary"]["fixed"]["slo_attainment"] for r in rows], color=FIXED, lw=2, marker="o", ms=3,
            label="fixed load")
    ax.plot(t, [100 * r["summary"]["baseline"]["slo_attainment"] for r in rows], color=BASE, lw=2, marker="o", ms=3,
            label="baseline probe")
    ax.set_ylabel("requests meeting the SLO (%)")
    ax.set_ylim(min(90, min(100 * r["summary"]["fixed"]["slo_attainment"] for r in rows) - 2), 100.5)
    _fmt(ax, md)
    ax.legend(fontsize=7)
    _title(ax, "Fig. 4  SLO attainment per window (TTFT <= 1 s, TPOT <= 10 ms, E2E <= 6 s)", syn)
    return _save(fig, plt, out, "p3_0_fig4_slo_goodput.png")


def fig5_base_vs_fixed(rows, out, syn=False):
    plt, _ = _plt(out)
    b = _series(rows, "baseline", "ttft_ms", "p50")
    f = _series(rows, "fixed", "ttft_ms", "p50")
    dn = day_night([r["summary"]["local_hour"] for r in rows])
    fig, ax = plt.subplots(figsize=(4.6, 4.2))
    for d, col, lab in ((1, CAT[0], "day window (09-21 ET)"), (0, CAT[1], "night window")):
        ax.scatter([x for x, k in zip(b, dn) if k == d], [y for y, k in zip(f, dn) if k == d], color=col, s=30,
                   edgecolor="white", linewidth=1, label=lab)
    lim = [min(b + f) * 0.95, max(b + f) * 1.05]
    ax.plot(lim, lim, color=INK2, lw=1, ls=":")
    ax.set_xlim(lim)
    ax.set_ylim(lim)
    ax.set_xlabel("baseline probe: window median TTFT (ms)")
    ax.set_ylabel("fixed load: window median TTFT (ms)")
    ax.legend(fontsize=7)
    _title(ax, "Fig. 5  Baseline vs fixed-load TTFT (one dot per window)", syn)
    return _save(fig, plt, out, "p3_0_fig5_baseline_vs_fixed.png")


def fig6_tokens(rows, out, cfg, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, ax = plt.subplots(figsize=(7.2, 3.0))
    _shade_night(ax, t)
    tpm = [r["summary"]["fixed"]["tpm"] / cfg["applied_quotas"]["tpm"] * 100 for r in rows]
    ax.plot(t, tpm, color=FIXED, lw=2, marker="o", ms=3, label="actual tokens/min, fixed phase (% of TPM quota)")
    ax.set_ylabel("% of applied TPM quota")
    ax.set_ylim(0, max(tpm) * 1.4)
    _fmt(ax, md)
    ax.legend(fontsize=7, loc="upper left")
    _title(ax, "Fig. 6  Actual token consumption relative to the 8M TPM quota", syn)
    return _save(fig, plt, out, "p3_0_fig6_tokens_quota.png")


def fig7_distributions(rows, events, out, syn=False):
    plt, _ = _plt(out)
    fig, ax = plt.subplots(figsize=(7.2, 3.4))
    data = [[e["ttft_ms"] for e in events[r["window"]] if e.get("phase") == "fixed" and e.get("success")] for r in rows]
    labs = [datetime.fromtimestamp(r["summary"]["start_ts"], timezone.utc).astimezone(NY).strftime("%H:%M") for r in rows]
    bp = ax.boxplot(data, whis=(5, 95), showfliers=False, patch_artist=True, widths=0.6)
    for b in bp["boxes"]:
        b.set(facecolor=BASE, edgecolor=FIXED, linewidth=1)
    for m in bp["medians"]:
        m.set(color=FIXED, linewidth=2)
    step = max(1, len(labs) // 12)
    ax.set_xticks(range(1, len(labs) + 1, step), labs[::step])
    ax.set_xlabel("window start (America/New_York)")
    ax.set_ylabel("fixed-load TTFT (ms; box IQR, whiskers p5-p95)")
    _title(ax, "Fig. 7  Fixed-load TTFT distribution in each window", syn)
    return _save(fig, plt, out, "p3_0_fig7_distributions.png")


def fig8_client(rows, out, syn=False):
    plt, md = _plt(out)
    t = _times(rows)
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(7.2, 4.4), sharex=True)
    for ax in (a1, a2):
        _shade_night(ax, t)
    a1.plot(t, [100 * (r["summary"]["client"]["cpu_cores_mean"] or 0) for r in rows], color=CAT[0], lw=2, marker="o", ms=3)
    a1.set_ylabel("client CPU (% of 1 core)")
    a1.set_ylim(0, None)
    a2.plot(t, _series(rows, "fixed", "dispatch_lag_ms", "p99"), color=CAT[0], lw=2, marker="o", ms=3)
    a2.set_ylabel("dispatch lag p99 (ms)")
    a2.set_ylim(0, None)
    _fmt(a2, md)
    _title(a1, "Fig. 8  Client health: CPU and dispatch lag per window", syn)
    return _save(fig, plt, out, "p3_0_fig8_client.png")


def all_figures(rows, events, cfg, out: Path, syn: bool) -> list[Path]:
    rows = sorted([r for r in rows if r["status"] == "completed" and r.get("summary")], key=lambda r: r["window"])
    return [fig1_ttft(rows, out, syn), fig2_tpot_e2e(rows, out, syn), fig3_errors(rows, out, syn), fig4_goodput(rows, out, syn),
            fig5_base_vs_fixed(rows, out, syn), fig6_tokens(rows, out, cfg, syn), fig7_distributions(rows, events, out, syn),
            fig8_client(rows, out, syn)]


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    from p3 import synth
    from p3.analysis import load_run
    from p3.workload import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    if a.synthetic:
        rows, ev = synth.campaign(cfg, seed=3, drift=lambda h: 1.15 if 9 <= h < 21 else 1.0, window_sd=0.04,
                                  stall_rate=0.002, err_rate=0.001)
        out = paths.PLOTS_DIR / "synthetic"
    else:
        rows, ev = load_run(paths.RUNS_DIR / cfg["campaign"])
        out = paths.PLOTS_DIR
    for p in all_figures(rows, ev, cfg, out, a.synthetic):
        print(p)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
