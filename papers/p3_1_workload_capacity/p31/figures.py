"""Figures 1-10 for P3.1.

    python -m p31.figures                 # real data -> experiments/plots/p3_1_fig{01..10}_*.png
    python -m p31.figures --synthetic     # validation set -> experiments/plots/synthetic/ (titles say SYNTHETIC)

Colour (validated with the dataviz palette validator, light surface): workloads W1-W4 = categorical slots 1-4
(blue, orange, aqua, yellow; adjacent CVD dE >= 11.8); load levels = one-hue ordinal ramp (blue 250/500/700).
Three workload hues are below 3:1 contrast on white, so every chart has a legend and a second encoding
(marker shape for load level, direct labels or facet titles for workloads). One y-axis per chart.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

import numpy as np

from p31 import paths
from p31.design import LEVELS
from p31.workload import WORKLOADS
from p3.analysis import NY  # noqa: E402
from p3.figures import GRID, INK, INK2, _plt, _save  # noqa: E402  (reused)

WCOL = {"W1": "#257de0", "W2": "#f47230", "W3": "#00b894", "W4": "#f2a600"}
LCOL = {"light": "#84b9f3", "medium": "#2370cd", "heavy": "#0e3d7e"}
LMARK = {"light": "o", "medium": "s", "heavy": "^"}
STATUS_MARK = {"pass": ("o", True), "fail_performance": ("o", False), "throttled_quota": ("x", True),
               "throttled_unknown": ("x", True), "client_invalid": ("d", False)}


def _title(ax, s, syn):
    ax.set_title(("SYNTHETIC (validation, not measurements): " if syn else "") + s, loc="left", fontsize=9, color=INK)


def _suptitle(fig, s, syn):
    fig.suptitle(("SYNTHETIC (validation, not measurements): " if syn else "") + s, x=0.01, ha="left", fontsize=9.5, color=INK)
    fig.tight_layout(rect=(0, 0.02, 1, 0.965))


def _wlabel(cfg, w):
    p = cfg["workloads"][w]
    return f"{w}: {p['input_target']:,} in / {p['output_target']:,} out"


def _t(ts):
    return datetime.fromtimestamp(ts, NY)


def _timefmt(ax, md):
    ax.xaxis.set_major_formatter(md.DateFormatter("%a %H:%M", tz=NY))
    for lab in ax.get_xticklabels():
        lab.set_rotation(30)
        lab.set_ha("right")


def fig01_capacity(steps, caps, cfg, out, syn):
    plt, md = _plt(out)
    fig, axs = plt.subplots(2, 2, figsize=(8.4, 6.2))
    for ax, w in zip(axs.flat, WORKLOADS):
        st = [s for s in steps if s["workload"] == w]
        mx = max([s["rate"] for s in st] + [1])
        ax.plot([0.4, mx * 1.15], [0.4, mx * 1.15], color=INK2, lw=1, ls=":", label="goodput = offered")
        nfail = 0
        for s in st:
            m, filled = STATUS_MARK.get(s["status"], ("o", True))
            gp = s["summary"]["goodput_rps"] or 0
            ax.scatter([s["rate"]], [max(gp, 0.3)], marker=m, s=36, color=WCOL[w], facecolors=WCOL[w] if filled else "white",
                       linewidths=1.5, zorder=3)
            if s["status"] != "pass":
                ax.annotate(f"{100 * (s['summary']['slo_attainment'] or 0):.0f}% SLO" if s["status"] == "fail_performance" else "429",
                            (s["rate"], max(gp, 0.3)), textcoords="offset points", xytext=(5, -10 - 9 * nfail), fontsize=7, color=INK2)
                nfail += 1
        c = caps.get(w, {})
        if c.get("quota_safe_ceiling_rps"):
            ax.axvline(c["quota_safe_ceiling_rps"], color=INK2, ls="--", lw=1, label="quota-safe ceiling (80% of quota)")
        if c.get("c_ref_rps"):
            ax.axvline(c["c_ref_rps"], color=WCOL[w], lw=2, label=f"C_ref {c['c_ref_rps']:.1f} RPS ({'lower bound' if c.get('lower_bound') else c.get('limit')})")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlabel("offered rate (requests/s, log)")
        ax.set_ylabel("SLO goodput (requests/s, log)")
        ax.set_title(_wlabel(cfg, w), fontsize=8, loc="left", color=INK)
        ax.legend(fontsize=6, loc="upper left")
    fig.text(0.01, 0.005, "filled = step passed; hollow = SLO/error/achieved-rate failure; x = HTTP 429; diamond = client gate failed",
             fontsize=7, color=INK2)
    _suptitle(fig, "Fig. 1  Capacity sweep per workload", syn)
    return _save(fig, plt, out, "p3_1_fig01_capacity.png")


def _by(series, w, lv):
    return sorted([s for s in series if s["workload"] == w and s["level"] == lv], key=lambda s: s["start_ts"])


def fig02_ttft(series, cfg, out, syn):
    plt, md = _plt(out)
    fig, axs = plt.subplots(4, 1, figsize=(7.6, 8.4), sharex=True)
    for ax, w in zip(axs, WORKLOADS):
        for lv in LEVELS:
            s = _by(series, w, lv)
            ax.plot([_t(x["start_ts"]) for x in s], [np.exp(x["measure_ttft_ms_y"]) for x in s], color=LCOL[lv], lw=2,
                    marker=LMARK[lv], ms=5, label=f"{lv} load")
        pr = sorted([x for x in series if x["workload"] == w], key=lambda x: x["start_ts"])
        ax.scatter([_t(x["start_ts"]) for x in pr], [np.exp(x["probe_ttft_ms_y"]) for x in pr], s=10, color="#9b9b9b",
                   label="reference probe (0.5 RPS)", zorder=2)
        ax.set_ylabel("median TTFT (ms)")
        ax.set_ylim(0, ax.get_ylim()[1] * 1.25)
        ax.set_title(_wlabel(cfg, w), fontsize=8, loc="left", color=INK)
        ax.legend(fontsize=6, ncol=4, loc="upper left")
    _timefmt(axs[-1], md)
    axs[-1].set_xlabel("session start (America/New_York)")
    _suptitle(fig, "Fig. 2  Session median TTFT over time, by workload and load level", syn)
    return _save(fig, plt, out, "p3_1_fig02_ttft_timeseries.png")


def fig03_tpot_e2e(series, cfg, out, syn):
    plt, md = _plt(out)
    fig, axs = plt.subplots(2, 4, figsize=(11, 5.0), sharex=True)
    for j, w in enumerate(WORKLOADS):
        for i, (key, lab) in enumerate((("measure_tpot_ms_y", "median TPOT (ms)"), ("measure_e2e_ms_y", "median e2e (ms)"))):
            ax = axs[i, j]
            for lv in LEVELS:
                s = _by(series, w, lv)
                ax.plot([_t(x["start_ts"]) for x in s], [np.exp(x[key]) for x in s], color=LCOL[lv], lw=1.6, marker=LMARK[lv],
                        ms=4, label=f"{lv}")
            ax.set_ylim(0, ax.get_ylim()[1] * 1.2)
            if j == 0:
                ax.set_ylabel(lab)
            if i == 0:
                ax.set_title(_wlabel(cfg, w), fontsize=8, loc="left", color=INK)
            if i == 1:
                _timefmt(ax, md)
    axs[0, 0].legend(fontsize=6, title="load", title_fontsize=6, loc="lower left")
    _suptitle(fig, "Fig. 3  TPOT and end-to-end latency over time", syn)
    return _save(fig, plt, out, "p3_1_fig03_tpot_e2e.png")


def fig04_tau_vs_load(a, cfg, out, syn):
    plt, _ = _plt(out)
    fig, ax = plt.subplots(figsize=(6.4, 4.0))
    lv = cfg["campaign"]["load_levels"]
    for k, w in enumerate(WORKLOADS):
        x = [100 * lv[l] + (k - 1.5) * 1.2 for l in LEVELS]
        e = [a["tau_ttft_pct"][f"{w}-{l}"] for l in LEVELS]
        y = [v["est"] for v in e]
        lo = [max(0.0, v["est"] - max(0.0, v["ci95"][0])) if v["ci95"] else 0 for v in e]
        hi = [max(0.0, v["ci95"][1] - v["est"]) if v["ci95"] else 0 for v in e]
        ax.errorbar(x, y, yerr=[lo, hi], color=WCOL[w], lw=2, marker="o", ms=6, capsize=3, label=_wlabel(cfg, w))
        ax.annotate(w, (x[-1], y[-1]), textcoords="offset points", xytext=(6, 0), fontsize=7, color=INK)
    ax.set_xticks([100 * lv[l] for l in LEVELS], [f"{l}\n{100 * lv[l]:.0f}% of C_ref" for l in LEVELS])
    ax.set_ylabel("temporal SD of session median TTFT, tau (%)")
    ax.set_ylim(0, ax.get_ylim()[1] * 1.15)
    ax.legend(fontsize=6, loc="upper left")
    _title(ax, "Fig. 4  Temporal variability vs relative offered load (95% CI, block jackknife)", syn)
    return _save(fig, plt, out, "p3_1_fig04_tau_vs_load.png")


def _scatter_time(ax, series, key, scale=100.0):
    for w in WORKLOADS:
        for lv in LEVELS:
            s = _by(series, w, lv)
            ax.scatter([_t(x["start_ts"]) for x in s], [scale * (x[key] or 0) for x in s], marker=LMARK[lv], s=22,
                       color=WCOL[w], edgecolors="white", linewidths=0.6, label=f"{w} {lv}" if lv == "heavy" else None)


def fig05_errors(series, cfg, out, syn):
    plt, md = _plt(out)
    fig, axs = plt.subplots(2, 1, figsize=(7.6, 5.0), sharex=True)
    for ax, key, lab in ((axs[0], "rate_429", "HTTP 429 (% of sent)"), (axs[1], "rate_503", "HTTP 503 (% of sent)")):
        _scatter_time(ax, series, key)
        ax.set_ylabel(lab)
        ax.set_ylim(0, max(1.0, ax.get_ylim()[1] * 1.2))
    axs[0].legend(fontsize=6, ncol=4, loc="upper left", title="colour = workload; o light, s medium, ^ heavy", title_fontsize=6)
    _timefmt(axs[1], md)
    tot429 = sum(x.get("rate_429") or 0 for x in series)
    _suptitle(fig, "Fig. 5  Throttling (429) and service-unavailable (503) rates per session" + ("" if tot429 else " (none)"), syn)
    return _save(fig, plt, out, "p3_1_fig05_errors.png")


def fig06_slo_goodput(series, cfg, out, syn):
    plt, md = _plt(out)
    fig, axs = plt.subplots(2, 1, figsize=(7.6, 5.0), sharex=True)
    _scatter_time(axs[0], series, "attainment")
    axs[0].set_ylabel("SLO attainment (%)")
    _scatter_time(axs[1], series, "goodput_ratio")
    axs[1].set_ylabel("SLO goodput / offered rate (%)")
    for ax in axs:
        lo = min(90.0, ax.get_ylim()[0])
        ax.set_ylim(lo, 100.8)
    axs[0].legend(fontsize=6, ncol=4, loc="lower left", title="colour = workload; o light, s medium, ^ heavy", title_fontsize=6)
    _timefmt(axs[1], md)
    _suptitle(fig, "Fig. 6  SLO attainment and goodput per session", syn)
    return _save(fig, plt, out, "p3_1_fig06_slo_goodput.png")


def fig07_heatmap(a, cfg, out, syn):
    plt, _ = _plt(out)
    from matplotlib.colors import LinearSegmentedColormap

    cmap = LinearSegmentedColormap.from_list("blue", ["#cce3fd", "#6aabf1", "#2370cd", "#0e3d7e"])
    M = np.array([[a["tau_ttft_pct"][f"{w}-{l}"]["est"] or 0 for l in LEVELS] for w in WORKLOADS])
    fig, ax = plt.subplots(figsize=(5.6, 4.0))
    im = ax.imshow(M, cmap=cmap, vmin=0, aspect="auto")
    ax.grid(False)
    for i, w in enumerate(WORKLOADS):
        for j, l in enumerate(LEVELS):
            v = a["tau_ttft_pct"][f"{w}-{l}"]
            ci = f"\n[{max(0, v['ci95'][0]):.1f}, {v['ci95'][1]:.1f}]" if v["ci95"] else ""
            ax.text(j, i, f"{v['est']:.1f}%{ci}", ha="center", va="center", fontsize=7,
                    color="white" if M[i, j] > 0.55 * M.max() else INK)
    ax.set_xticks(range(3), LEVELS)
    ax.set_yticks(range(4), [_wlabel(cfg, w) for w in WORKLOADS], fontsize=7)
    fig.colorbar(im, ax=ax, label="tau: temporal SD of session median TTFT (%)")
    _title(ax, "Fig. 7  Temporal variability, workload x load level", syn)
    return _save(fig, plt, out, "p3_1_fig07_heatmap.png")


def fig08_false_regressions(a, out, syn):
    plt, _ = _plt(out)
    fig, axs = plt.subplots(1, 3, figsize=(10, 3.6), sharey=True)
    det = ["N1", "N2", "N3", "C2"]
    pc = a["RQ4_positive_controls_synthetic"]["0.1"]
    for ax, lv in zip(axs, LEVELS):
        x = np.arange(len(det))
        fp = [100 * (a["RQ4_false_regressions_by_level"][lv][d] or 0) for d in det]
        pw = [100 * (pc[lv][d] or 0) for d in det]
        ax.bar(x - 0.2, fp, 0.38, color="#f47230", label="A/A false flags (identical configuration)")
        ax.bar(x + 0.2, pw, 0.38, color="#257de0", label="flags with +10% injected (synthetic positive control)")
        ax.axhline(5, color=INK2, ls=":", lw=1)
        ax.set_xticks(x, det)
        ax.set_title(f"{lv} load ({a['RQ4_false_regressions_by_level'][lv]['pairs']} pairs)", fontsize=8, loc="left", color=INK)
    axs[0].set_ylabel("share of session pairs flagged (%)")
    axs[0].set_ylim(0, 105)
    axs[0].legend(fontsize=6, loc="upper left")
    fig.text(0.01, -0.02, "N1 Mann-Whitney; N2 |change of median| > 5%; N3 bootstrap CI of median ratio; "
             "C2 probe-calibrated difference-in-differences. Dotted line: 5%.", fontsize=7, color=INK2)
    _suptitle(fig, "Fig. 8  False regression detection vs load", syn)
    return _save(fig, plt, out, "p3_1_fig08_false_regressions.png")


def fig09_calibration(a, cfg, out, syn):
    plt, _ = _plt(out)
    fig, ax = plt.subplots(figsize=(5.2, 4.6))
    mx = 0.0
    for w in WORKLOADS:
        for lv in LEVELS:
            v = a["RQ5_raw_vs_adjusted_tau_pct"][f"{w}-{lv}"]
            ax.scatter([v["raw"]], [v["adjusted"]], color=WCOL[w], marker=LMARK[lv], s=46, edgecolors="white",
                       label=f"{w} {lv}")
            mx = max(mx, v["raw"] or 0, v["adjusted"] or 0)
    ax.plot([0, mx * 1.1], [0, mx * 1.1], color=INK2, ls=":", lw=1)
    ax.text(0.98, 0.02, "below the dotted line: the probe\nremoves temporal variability", transform=ax.transAxes, ha="right",
            va="bottom", fontsize=7, color=INK2)
    ax.set_xlabel("raw tau (%)")
    ax.set_ylabel("probe-adjusted tau (%)")
    ax.legend(fontsize=5.5, ncol=2, loc="upper left")
    _title(ax, "Fig. 9  Baseline calibration: raw vs probe-adjusted variability", syn)
    return _save(fig, plt, out, "p3_1_fig09_calibration.png")


def fig10_order(a, series, out, syn):
    plt, _ = _plt(out)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(9.4, 3.6), gridspec_kw={"width_ratios": [1, 1.6]})
    oe = a["RQ5_order_effects"]
    for k, (key, lab) in enumerate((("probe_first_minus_last_measure_log", "measured TTFT"),
                                    ("probe_first_minus_last_probe_log", "probe TTFT"))):
        v = oe[key]
        est = 100 * np.expm1(v["est"])
        lo, hi = (100 * np.expm1(v["ci95"][0]), 100 * np.expm1(v["ci95"][1])) if v["ci95"] else (est, est)
        a1.errorbar([est], [k], xerr=[[est - lo], [hi - est]], color="#257de0", marker="o", ms=7, capsize=4, lw=2)
    a1.axvline(0, color=INK2, lw=1)
    a1.set_yticks([0, 1], ["measured TTFT", "probe TTFT"])
    a1.set_ylim(-0.7, 1.7)
    a1.set_xlabel("probe first minus probe last (%, 95% CI)")
    res = [(x["slot"], x.get("_res")) for x in series if x.get("_res") is not None]
    if res:
        s, r = zip(*res)
        a2.scatter(s, 100 * np.expm1(np.array(r)), s=14, color="#9b9b9b")
        m = [np.mean([100 * np.expm1(v) for ss, v in res if ss == q]) for q in range(12)]
        a2.plot(range(12), m, color="#257de0", lw=2, marker="o", ms=5, label="mean per slot")
        a2.legend(fontsize=7)
    a2.axhline(0, color=INK2, lw=1)
    a2.set_xticks(range(12), [str(i + 1) for i in range(12)])
    a2.set_xlabel("slot position within the 4 h block")
    a2.set_ylabel("residual of log median TTFT (%)")
    sp = oe["slot_position_spearman"]
    a2.set_title(f"Spearman rho {sp['rho'] or 0:.2f}, permutation p {sp['p']:.2f}", fontsize=8, loc="left", color=INK)
    _suptitle(fig, "Fig. 10  Execution-order effects", syn)
    return _save(fig, plt, out, "p3_1_fig10_order_effects.png")


def all_figures(steps, caps, rows, events, a, cfg, out: Path, syn: bool, series_res=None) -> list[Path]:
    series = series_res or a["series"]
    return [fig01_capacity(steps, caps, cfg, out, syn), fig02_ttft(series, cfg, out, syn), fig03_tpot_e2e(series, cfg, out, syn),
            fig04_tau_vs_load(a, cfg, out, syn), fig05_errors(series, cfg, out, syn), fig06_slo_goodput(series, cfg, out, syn),
            fig07_heatmap(a, cfg, out, syn), fig08_false_regressions(a, out, syn), fig09_calibration(a, cfg, out, syn),
            fig10_order(a, series, out, syn)]


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    import json

    from p31 import synth
    from p31.analysis import analyze, load_run, mark_slo, order_effects, session_table
    from p31.runner import _jsonl, run_dir
    from p31.workload import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true")
    a_ = ap.parse_args(argv)
    cfg = load_config()
    if a_.synthetic:
        steps, caps = synth.sweep(cfg, boundary={"W3": 40}, throttle_at={"W4": 19})
        c_ref = {w: caps[w]["c_ref_rps"] for w in WORKLOADS}
        rows, ev, _ = synth.campaign(cfg, c_ref=c_ref, amp=1.0, order=0.02, p429=0.002, max_requests=400, seed=3)
        out = paths.PLOTS_DIR / "synthetic"
    else:
        d = run_dir()
        steps = _jsonl(d / "steps.jsonl")
        caps = json.loads((d / "capacity.json").read_text())
        rows, ev, _ = load_run(d)
        out = paths.PLOTS_DIR
    mark_slo(ev, rows, cfg)
    an = analyze(rows, ev, cfg)
    tab = session_table(rows, ev)
    order_effects(tab)
    for p in all_figures(steps, caps, rows, ev, an, cfg, out, a_.synthetic, series_res=tab):
        print(p)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
