"""Phase-2 figures (measured data only). python -m slc.capacity.phase2_figures -> experiments/plots/capacity/phase2_*.png

Style as slc.capacity.figures: one y-axis per chart, ordinal blue ramps for max_tokens / load,
categorical blue / orange / aqua in fixed order, legends plus direct labels for <= 3 series.
"""

from __future__ import annotations

import collections
from pathlib import Path

import numpy as np

from slc.capacity.figures import CAT, INK, INK2, OUT, RAMP3, _plt, _save, _title
from slc.capacity.realistic_analysis import load_events, load_windows

ARMS = (("R1", 128), ("R2", 4096), ("R3", 10000))


def calibration(out: Path = OUT) -> Path:
    plt = _plt(out)
    ws = sorted(load_windows("C"), key=lambda w: w["level"])
    x = [w["level"] for w in ws]
    fig, ax = plt.subplots(figsize=(6.0, 3.4))
    for (q, lab), col in zip((("p50", "p50"), ("p95", "p95"), ("p99", "p99")), RAMP3):
        y = [w["summary"]["ttft_ms"][q] for w in ws]
        ax.plot(x, y, color=col, lw=2, marker="o", ms=5, label=f"TTFT {lab}")
        ax.annotate(f"TTFT {lab}", (x[-1], y[-1]), xytext=(6, 0), textcoords="offset points", va="center", color=INK, fontsize=8)
    ax.set_xticks(x)
    ax.set_xlabel("offered rate (requests/s, open-loop Poisson)")
    ax.set_ylabel("time to first token (ms)")
    ax.set_ylim(0, None)
    ax.set_xlim(0, 19.5)
    ax.legend(loc="lower left", fontsize=8)
    _title(ax, "Calibration: TTFT does not rise from 1 to 16 RPS (0 errors in 3,398 requests)", False)
    return _save(fig, plt, out, "phase2_calibration_ttft.png")


def shapes(out: Path = OUT) -> Path:
    plt = _plt(out)
    ws = load_windows("D")
    by = collections.defaultdict(list)
    for w in ws:
        by[w["window_id"].split("-")[-1]].append(w["summary"])
    ids = sorted(by)
    fig, ax = plt.subplots(figsize=(6.4, 3.4))
    for i, sid in enumerate(ids):
        for s in by[sid]:
            ax.plot([i, i], [s["ttft_ms"]["p50"], s["ttft_ms"]["p95"]], color=CAT[0], lw=1.5, alpha=0.6)
            ax.plot(i, s["ttft_ms"]["p50"], "o", color=CAT[0], ms=6, mec="white", mew=1)
            ax.plot(i, s["ttft_ms"]["p95"], "s", color=CAT[1], ms=6, mec="white", mew=1)
    ax.plot([], [], "o", color=CAT[0], label="TTFT p50 (each rep)")
    ax.plot([], [], "s", color=CAT[1], label="TTFT p95 (each rep)")
    names = {"W1": "W1\nsteady", "W2": "W2\nPoisson", "W3": "W3\nbursts", "W4": "W4\nmixed", "W5": "W5\nsinusoid",
             "W6": "W6\nlong clusters"}
    ax.set_xticks(range(len(ids)), [names[i] for i in ids])
    ax.set_ylabel("time to first token (ms)")
    ax.set_ylim(0, None)
    ax.legend(loc="lower right", fontsize=8)
    _title(ax, "Workload shapes at 8 RPS mean: TTFT nearly unchanged, 0 provider errors", False)
    return _save(fig, plt, out, "phase2_shapes_ttft.png")


def tokens_paired(out: Path = OUT) -> Path:
    plt = _plt(out)
    ws = load_windows("E", recompute=False)
    v = {(w["block"], w["arm"]): w["summary"]["ttft_ms"]["p50"] for w in ws}
    blocks = sorted({w["block"] for w in ws})
    fig, ax = plt.subplots(figsize=(6.0, 3.4))
    for b in blocks:
        ax.plot(range(3), [v[(b, a)] for a, _ in ARMS], color="#c4c4c4", lw=1, zorder=1)
    for i, ((a, mt), col) in enumerate(zip(ARMS, RAMP3)):
        ys = [v[(b, a)] for b in blocks]
        ax.scatter([i] * len(ys), ys, color=col, s=36, edgecolor="white", linewidth=1, zorder=2)
        ax.annotate(f"mean {np.mean(ys):.0f} ms", (i, max(ys)), xytext=(0, 8), textcoords="offset points", ha="center",
                    color=INK, fontsize=8)
    ax.set_xticks(range(3), [f"max_tokens {mt:,}" for _, mt in ARMS])
    ax.set_ylabel("window median TTFT (ms)")
    ax.set_xlim(-0.5, 2.5)
    ax.set_ylim(180, 320)
    _title(ax, "E: max_tokens 10,000 is faster in all 8 blocks (grey lines join a block)", False)
    return _save(fig, plt, out, "phase2_tokens_ttft_paired.png")


def tokens_output_concentration(out: Path = OUT) -> Path:
    plt = _plt(out)
    ws = load_windows("E", recompute=False)
    c = {a: collections.defaultdict(collections.Counter) for a, _ in ARMS}
    dec = {a: [] for a, _ in ARMS}
    for w in ws:
        for e in load_events("E", w["window_id"], "client"):
            if e.get("success") and (e.get("output_tokens") or 0) > 1:
                c[w["arm"]][e["prompt_index"]][e["output_tokens"]] += 1
                dec[w["arm"]].append((e["e2e_ms"] - e["ttft_ms"]) / (e["output_tokens"] - 1))
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(8.4, 3.2))
    a1.set_axisbelow(True)
    shares = []
    for a, _ in ARMS:
        shares.append(np.mean([cc.most_common(1)[0][1] / sum(cc.values()) for cc in c[a].values()]))
    a1.bar(range(3), shares, color=RAMP3, width=0.6, edgecolor="white", linewidth=2)
    for i, s in enumerate(shares):
        a1.annotate(f"{s:.0%}", (i, s), xytext=(0, 3), textcoords="offset points", ha="center", color=INK, fontsize=8)
    a1.set_xticks(range(3), [f"{mt:,}" for _, mt in ARMS])
    a1.set_xlabel("max_tokens")
    a1.set_ylabel("share at the prompt's modal length")
    a1.set_ylim(0, 1.05)
    _title(a1, "Same prompt, temperature 0:\nhow often the output length repeats", False)
    for i, (a, _) in enumerate(ARMS):
        d = np.asarray(dec[a])
        q = np.quantile(d, [0.05, 0.25, 0.5, 0.75, 0.95])
        a2.plot([i, i], [q[0], q[4]], color=RAMP3[i], lw=1.5)
        a2.plot([i, i], [q[1], q[3]], color=RAMP3[i], lw=7, solid_capstyle="butt")
        a2.plot(i, q[2], "o", color="white", ms=4)
        a2.annotate(f"{q[2]:.2f}", (i, q[2]), xytext=(10, 0), textcoords="offset points", va="center", color=INK, fontsize=8)
    a2.set_xticks(range(3), [f"{mt:,}" for _, mt in ARMS])
    a2.set_xlabel("max_tokens")
    a2.set_ylabel("ms per output token after the first")
    a2.set_ylim(0, None)
    _title(a2, "Decode time per token\n(median, IQR bar, 5-95% line)", False)
    fig.tight_layout()
    return _save(fig, plt, out, "phase2_tokens_serving_signature.png")


def xclient(out: Path = OUT) -> Path | None:
    plt = _plt(out)
    ws = [w for w in load_windows("F", recompute=False) if w["role"] == "A"]
    if not ws:
        return None
    v = {(w["rep"], w["condition"]): w["summary"]["ttft_ms"]["p50"] for w in ws}
    reps = sorted({w["rep"] for w in ws})
    conds = ["B0", "B1", "B2", "B3"]
    labels = {"B0": "B0\nnone", "B1": "B1\n4 RPS, 1k", "B2": "B2\n12 RPS, 10k", "B3": "B3\n0-12 RPS, mixed"}
    fig, ax = plt.subplots(figsize=(6.2, 3.4))
    for r in reps:
        ax.plot(range(4), [v.get((r, c), np.nan) for c in conds], color="#c4c4c4", lw=1, zorder=1)
    for i, c in enumerate(conds):
        ys = [v[(r, c)] for r in reps if (r, c) in v]
        ax.scatter([i] * len(ys), ys, color=CAT[0], s=36, edgecolor="white", linewidth=1, zorder=2)
        ax.annotate(f"mean {np.mean(ys):.0f}", (i, max(ys)), xytext=(0, 8), textcoords="offset points", ha="center",
                    color=INK, fontsize=8)
    ax.set_xticks(range(4), [labels[c] for c in conds])
    ax.set_xlabel("background client B (rate, max_tokens)")
    ax.set_ylabel("foreground A: window median TTFT (ms)")
    ax.set_ylim(150, None)
    _title(ax, "F: foreground client A (4 RPS, max_tokens 128) under each background condition", False)
    return _save(fig, plt, out, "phase2_xclient_foreground_ttft.png")


def main() -> int:  # pragma: no cover
    for f in (calibration, shapes, tokens_paired, tokens_output_concentration, xclient):
        print(f())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
