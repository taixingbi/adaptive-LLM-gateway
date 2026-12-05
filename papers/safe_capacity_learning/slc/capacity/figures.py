"""Reproducible figures for the capacity phase (matplotlib, one y-axis per chart).

Ordered treatments (max_tokens, concurrency) use one-hue blue ramps (ordinal),
categorical identity uses blue / orange / aqua in fixed order. Any figure made
from synthetic rows says SYNTHETIC in its title.
"""

from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

import numpy as np

from slc.paths import PLOTS_DIR

OUT = PLOTS_DIR / "capacity"
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
CAT = ["#257de0", "#f47230", "#00b894"]
RAMP3 = ["#84b9f3", "#257de0", "#0f4a96"]
RAMP4 = ["#9dc8f7", "#519ced", "#2370cd", "#0e3d7e"]
RAMP5 = ["#9dc8f7", "#6aabf1", "#257de0", "#1b64be", "#0e3d7e"]


def _plt(out: Path):
    os.environ.setdefault("MPLCONFIGDIR", str(out / ".mplconfig"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 9, "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2,
                         "ytick.color": INK2, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
                         "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
                         "savefig.dpi": 200, "savefig.bbox": "tight"})
    return plt


def _title(ax, text: str, synthetic: bool) -> None:
    ax.set_title(("SYNTHETIC (not measurements): " if synthetic else "") + text, fontsize=9, color=INK, loc="left")


def _ramp(k: int) -> list[str]:
    return {3: RAMP3, 4: RAMP4, 5: RAMP5}.get(k, RAMP5[:k] if k <= 5 else RAMP5 + RAMP5)


def _save(fig, plt, out: Path, name: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / name
    fig.savefig(p)
    plt.close(fig)
    return p


# ---------------------------------------------------------------------------
# E1-R
# ---------------------------------------------------------------------------
def e1r_paired(res: dict, *, out: Path = OUT, synthetic: bool = False) -> Path:
    plt = _plt(out)
    arms = list(res["per_arm"])
    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    by = defaultdict(dict)
    for r in res["trials"].values():
        if r["block"] in res["valid_blocks"]:
            by[r["block"]][r["arm"]] = 100 * r["capacity_503_share"]
    for b, v in by.items():
        ax.plot(range(len(arms)), [v.get(a, np.nan) for a in arms], color=GRID, lw=1, zorder=1)
    for i, a in enumerate(arms):
        ys = [v[a] for v in by.values() if a in v]
        ax.scatter(np.full(len(ys), i) + np.linspace(-0.08, 0.08, len(ys)), ys, s=22, color=_ramp(len(arms))[i],
                   edgecolor="white", linewidth=0.8, zorder=2, label=f"{a}")
    mt = res.get("max_tokens", {})
    ax.set_xticks(range(len(arms)), [f"{a}\nmax_tokens {mt[a]}" if a in mt else a for a in arms])
    ax.set_ylabel("capacity-limit 503s, % of offered requests")
    p = res["primary"]
    _title(ax, "E1-R: per-trial 503 share by arm (grey lines join one block)", synthetic)
    ax.text(0.0, -0.28, f"{p['comparison']}: mean {100 * (p['mean'] or 0):.2f} pp, sign-flip p = {p['sign_flip_p']:.3g}, "
            f"{res['n_valid_blocks']} valid blocks", transform=ax.transAxes, fontsize=7.5, color=INK2)
    return _save(fig, plt, out, "e1r_paired_503.png")


def e1r_ttft(res: dict, *, out: Path = OUT, synthetic: bool = False) -> Path:
    plt = _plt(out)
    arms = list(res["per_arm"])
    fig, ax = plt.subplots(figsize=(5.6, 3.2))
    data = [[r["ttft_ms"][0.5] for r in res["trials"].values() if r["arm"] == a and r["block"] in res["valid_blocks"]
             and r["ttft_ms"][0.5] is not None] for a in arms]
    bp = ax.boxplot(data, widths=0.45, patch_artist=True, medianprops={"color": INK})
    for patch, c in zip(bp["boxes"], _ramp(len(arms))):
        patch.set_facecolor(c)
        patch.set_edgecolor(INK2)
    ax.set_xticks(range(1, len(arms) + 1), arms)
    ax.set_ylabel("per-trial TTFT p50 (ms), successful requests")
    _title(ax, "E1-R: time to first token by arm", synthetic)
    return _save(fig, plt, out, "e1r_ttft.png")


# ---------------------------------------------------------------------------
# E1-D (six required plots)
# ---------------------------------------------------------------------------
def _cell_rates(rows: list[dict]) -> dict[tuple[int, int], float]:
    agg = defaultdict(lambda: [0, 0])
    for r in rows:
        a = agg[(r["n"], r["max_tokens"])]
        a[0] += r["n_capacity_503"]
        a[1] += r["n_offered"]
    return {k: v[0] / v[1] for k, v in agg.items() if v[1]}


def e1d_all(rows: list[dict], *, out: Path = OUT, synthetic: bool = False) -> list[Path]:
    plt = _plt(out)
    rates = _cell_rates(rows)
    ns = sorted({k[0] for k in rates})
    ms = sorted({k[1] for k in rates})
    grid_ns = [n for n in ns if sum((n, m) in rates for m in ms) >= 3]
    grid_ms = [m for m in ms if sum((n, m) in rates for n in ns) >= 3]
    paths = []

    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    for i, n in enumerate(grid_ns):
        xs = [m for m in grid_ms if (n, m) in rates]
        ax.plot(xs, [100 * rates[(n, m)] for m in xs], marker="o", ms=4, lw=2, color=_ramp(len(grid_ns))[i], label=f"{n} concurrent")
    ax.set_xscale("log")
    ax.set_xlabel("max_tokens per request")
    ax.set_ylabel("capacity-limit 503s, % of offered")
    ax.legend(fontsize=7.5)
    _title(ax, "E1-D (1): max_tokens vs 503 rate", synthetic)
    paths.append(_save(fig, plt, out, "e1d_1_max_tokens.png"))

    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    for i, m in enumerate(grid_ms):
        xs = [n for n in grid_ns if (n, m) in rates]
        ax.plot(xs, [100 * rates[(n, m)] for n in xs], marker="o", ms=4, lw=2, color=_ramp(len(grid_ms))[i], label=f"max_tokens {m}")
    ax.set_xlabel("requests in flight together (burst size)")
    ax.set_ylabel("capacity-limit 503s, % of offered")
    ax.legend(fontsize=7.5)
    _title(ax, "E1-D (2): concurrency vs 503 rate", synthetic)
    paths.append(_save(fig, plt, out, "e1d_2_concurrency.png"))

    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    iso = {(r["n"], r["max_tokens"]) for r in rows if r.get("kind") == "iso" or r.get("iso_target")}
    for (n, m), v in rates.items():
        x = n * (384 + m) / 8e6
        ax.scatter(x, 100 * v, s=26, color=CAT[1] if (n, m) in iso else CAT[0], edgecolor="white", linewidth=0.8)
    ax.scatter([], [], color=CAT[0], label="grid cell")
    ax.scatter([], [], color=CAT[1], label="iso-reservation cell")
    ax.set_xlabel("aggregate nominal reservation (× 8M TPM quota)")
    ax.set_ylabel("capacity-limit 503s, % of offered")
    ax.legend(fontsize=7.5)
    _title(ax, "E1-D (3): nominal outstanding reservation vs 503 rate", synthetic)
    paths.append(_save(fig, plt, out, "e1d_3_nominal.png"))

    fig, ax = plt.subplots(figsize=(5.2, 3.4))
    mat = np.array([[rates.get((n, m), np.nan) * 100 for m in grid_ms] for n in grid_ns])
    im = ax.imshow(mat, cmap="Blues", aspect="auto", origin="lower")
    ax.set_xticks(range(len(grid_ms)), grid_ms)
    ax.set_yticks(range(len(grid_ns)), grid_ns)
    ax.set_xlabel("max_tokens")
    ax.set_ylabel("concurrency")
    ax.grid(False)
    for i in range(len(grid_ns)):
        for j in range(len(grid_ms)):
            if not np.isnan(mat[i, j]):
                ax.text(j, i, f"{mat[i, j]:.2f}", ha="center", va="center", fontsize=7,
                        color="white" if mat[i, j] > np.nanmax(mat) * 0.6 else INK)
    fig.colorbar(im, ax=ax, label="503 %")
    _title(ax, "E1-D (4): max_tokens × concurrency", synthetic)
    paths.append(_save(fig, plt, out, "e1d_4_heatmap.png"))

    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    for r in rows:
        cons = r.get("consumed_tokens", r["n_offered"] * 485)
        ax.scatter(cons / 1e6, 100 * r["n_capacity_503"] / r["n_offered"], s=14, color=CAT[0], alpha=0.7, edgecolor="none")
    ax.set_xlabel("actual tokens consumed in the trial (M)")
    ax.set_ylabel("capacity-limit 503s, % of offered")
    _title(ax, "E1-D (5): actual consumption vs 503 rate (per trial)", synthetic)
    paths.append(_save(fig, plt, out, "e1d_5_consumption.png"))

    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    data = [[r["ttft_p50_ms"] for r in rows if r["max_tokens"] == m and r.get("ttft_p50_ms") is not None] for m in grid_ms]
    if any(data):
        bp = ax.boxplot([d or [np.nan] for d in data], widths=0.45, patch_artist=True, medianprops={"color": INK})
        for patch, c in zip(bp["boxes"], _ramp(len(grid_ms))):
            patch.set_facecolor(c)
            patch.set_edgecolor(INK2)
        ax.set_xticks(range(1, len(grid_ms) + 1), grid_ms)
    ax.set_xlabel("max_tokens")
    ax.set_ylabel("per-trial TTFT p50 (ms)")
    _title(ax, "E1-D (6): TTFT by treatment", synthetic)
    paths.append(_save(fig, plt, out, "e1d_6_ttft.png"))
    return paths


# ---------------------------------------------------------------------------
# E1-S and E2
# ---------------------------------------------------------------------------
def e1s_timeline(summaries: dict[str, dict], pressure_s: float, *, out: Path = OUT, synthetic: bool = False) -> Path:
    plt = _plt(out)
    fig, ax = plt.subplots(figsize=(6.0, 3.2))
    for i, (label, s) in enumerate(summaries.items()):
        c = np.asarray(s["per_bin_503"])
        ax.plot(np.arange(len(c)) * s["bin_s"], c, lw=1.6, color=CAT[i % 3], label=label)
    ax.axvspan(0, pressure_s, color=GRID, alpha=0.6, lw=0)
    ax.annotate("pressure on", (pressure_s / 2, 1.0), xycoords=("data", "axes fraction"), ha="center", va="top",
                fontsize=7.5, color=INK2)
    ax.set_xlabel("seconds since pressure start")
    ax.set_ylabel("capacity-limit 503s per bin")
    ax.legend(fontsize=7.5)
    _title(ax, "E1-S: 503s over time", synthetic)
    return _save(fig, plt, out, "e1s_timeline.png")


def e2_foreground(res: dict, *, out: Path = OUT, synthetic: bool = False) -> Path:
    plt = _plt(out)
    conds = sorted(res["per_condition"])
    fig, ax = plt.subplots(figsize=(5.6, 3.2))
    for i, c in enumerate(conds):
        ys = [y for y in res["per_condition"][c]["A_exposed_minus_baseline_ttft_p50_ms"] if y == y]
        ax.scatter(np.full(len(ys), i), ys, s=26, color=CAT[0], edgecolor="white", linewidth=0.8)
    ax.axhline(0, color=INK2, lw=1)
    ax.set_xticks(range(len(conds)), [f"{c}\nA 503: {res['per_condition'][c]['A_exposed_capacity_503']}"
                                      f"\nB 503: {res['per_condition'][c]['B_capacity_503']}" for c in conds])
    ax.set_ylabel("A's TTFT p50 change (ms)\nexposed minus baseline")
    _title(ax, "E2 pilot: foreground client A by background condition", synthetic)
    return _save(fig, plt, out, "e2_pilot_foreground.png")


# ---------------------------------------------------------------------------
# P0 audit (window-2 exploratory data)
# ---------------------------------------------------------------------------
def p0_timeline(audit: dict, *, out: Path = OUT) -> Path:
    """Per-trial capacity-503 count across window 2 (New York time), by arm."""
    from datetime import datetime

    plt = _plt(out)
    fig, ax = plt.subplots(figsize=(6.4, 3.2))
    for i, arm in enumerate(("M_lo", "M_hi")):
        rs = [r for r in audit["trials"] if r["arm"] == arm]
        xs = [datetime.strptime(r["completed_ny"], "%H:%M") for r in rs]
        ax.scatter(xs, [r["n_503_cond"] for r in rs], s=22, color=CAT[i], edgecolor="white", linewidth=0.8,
                   label=f"{arm} (max_tokens {'128' if arm == 'M_lo' else '10,000'}), {sum(r['n_503_cond'] for r in rs)} total")
    import matplotlib.dates as mdates

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.set_xlabel("trial completed (New York time, 2026-12-05)")
    ax.set_ylabel("capacity-limit 503s per trial\n(of 913-1,521 conditioners)")
    ax.legend(fontsize=7.5, loc="upper right")
    _title(ax, "P0 audit (EXPLORATORY): 503s concentrate in a few large-max_tokens trials", False)
    return _save(fig, plt, out, "p0_503_by_trial_time.png")


def p0_workers(audit: dict, *, out: Path = OUT) -> Path:
    """503 counts by worker process for the trials with >= 5 503s (MC p from the audit)."""
    plt = _plt(out)
    wc = audit["worker_clustering"]
    tids = sorted(wc, key=lambda t: -wc[t]["n_503"])
    cols = 3
    rows = int(np.ceil(len(tids) / cols))
    fig, axes = plt.subplots(rows, cols, figsize=(6.4, 2.0 * rows + 0.6))
    axes = np.atleast_1d(axes).ravel()
    for ax, t in zip(axes, tids):
        ax.bar(range(8), wc[t]["by_process"], color=CAT[0], width=0.8)
        ax.set_xticks(range(8), [str(i) for i in range(8)], fontsize=6.5)
        ax.tick_params(axis="y", labelsize=6.5)
        ax.set_title(f"{t}\n{wc[t]['n_503']} 503s, p = {wc[t]['p_mc']:.2g}", fontsize=7, color=INK, loc="left")
        ax.grid(axis="x", visible=False)
        ax.set_axisbelow(True)
    for ax in axes[len(tids):]:
        ax.axis("off")
    fig.suptitle("P0 audit (EXPLORATORY): 503s per worker process (each has its own client and connection pool).\n"
                 "Uniform spread expected if 503s hit requests at random; p = Monte Carlo test per trial.",
                 fontsize=8, color=INK, x=0.01, ha="left", y=1.0)
    fig.supxlabel("worker process", fontsize=7.5)
    fig.supylabel("503s", fontsize=7.5)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    return _save(fig, plt, out, "p0_503_by_worker.png")
