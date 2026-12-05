"""SIMULATION studies of E1-L robustness and power. Not AWS results.

All outputs are written under experiments/{summaries,plots}/reservation/simulation/
and every figure title says SIMULATION.
"""

from __future__ import annotations

import json
import os
import random

from slc.paths import PLOTS_DIR, SUMMARIES_DIR
from slc.reservation import e1l
from slc.reservation.probe import HYPOTHESES, SWEEP, ProbeDesign, pairwise_discriminability, sweep_pattern

OUT_S = SUMMARIES_DIR / "reservation" / "simulation"
OUT_P = PLOTS_DIR / "reservation" / "simulation"
# Representative 4,000-RPM / 8M-TPM design with ~520-token prompts (final design
# is re-solved from measured duration and dispatch spread).
DESIGN = ProbeDesign(q_tpm=8e6, q_rpm=4000, input_tokens=520, n_conditioner=900, n_probe=1100)


def _plt():
    os.environ.setdefault("MPLCONFIGDIR", str(OUT_P / ".mplconfig"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def capacity_robustness(multiples=(1.0, 1.25, 1.5, 2.0, 3.0), latency_s=1.0, spread_s=0.2) -> dict:
    out = {}
    for k in multiples:
        pat = sweep_pattern(DESIGN, seeds=2, latency_s=latency_s, dispatch_spread_s=spread_s, capacity_multiple=k)
        out[str(k)] = {"pattern": pat, "pairs": pairwise_discriminability(pat)}
    return out


def timing_grid(durations=(0.5, 1.0, 2.0, 4.0), spreads=(0.1, 0.25, 0.5, 1.0, 2.0)) -> dict:
    grid = {}
    for d in durations:
        for s in spreads:
            pat = sweep_pattern(DESIGN, seeds=1, latency_s=d, dispatch_spread_s=s, sweep=("during", 0.0, 5.0))
            pairs = pairwise_discriminability(pat)
            grid[f"{d}|{s}"] = {"H0_vs_H1": pairs["H0 vs H1"]["max_gap"], "H1_vs_H2_bucket": pairs["H1 vs H2_bucket"]["max_gap"]}
    return grid


def power(reps_list=(2, 3, 5), n_sim=200, between_sd=0.10, latency_s=1.0, spread_s=0.2, seed=7) -> dict:
    """P(pre-declared verdict == true hypothesis) with binomial probe noise
    (n_probe probes) plus between-trial SD in the throttle probability."""
    rng = random.Random(seed)
    base = sweep_pattern(DESIGN, seeds=2, latency_s=latency_s, dispatch_spread_s=spread_s)
    expected = {"H0": "H0 supported", "H1": "H1 supported", "H2_bucket": "H2_bucket supported", "H2_window": "H2_window supported"}
    out = {}
    for reps in reps_list:
        out[reps] = {}
        for h in HYPOTHESES:
            hits = 0
            for _ in range(n_sim):
                trials = []
                for dl in SWEEP:
                    p_eff = base[h][str(dl)]
                    for r in range(1, reps + 1):
                        for arm, p in (("M_lo", 0.0), ("M_hi", p_eff)):
                            pp = min(1.0, max(0.0, p + (rng.gauss(0, between_sd) if p > 0 else 0.0)))
                            k = sum(1 for _ in range(DESIGN.n_probe // 10) if rng.random() < pp)  # 1/10 subsample for speed
                            trials.append({"delay": str(dl), "rep": r, "arm": arm, "probe_throttle": k / (DESIGN.n_probe // 10), "excluded": False})
                v = e1l.verdict(e1l.cell_effects(trials), {"ok": True})["verdict"]
                hits += v.startswith(expected[h])
            out[reps][h] = hits / n_sim
    return out


def run_all() -> dict:
    OUT_S.mkdir(parents=True, exist_ok=True)
    OUT_P.mkdir(parents=True, exist_ok=True)
    res = {"design": DESIGN.to_dict(), "capacity": capacity_robustness(), "timing": timing_grid(), "power": power()}
    (OUT_S / "e1l_simulation_studies.json").write_text(json.dumps(res, indent=2, default=str))
    plt = _plt()
    # Fig S1: predicted sweep patterns at capacity 1x and 2x
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.6), sharey=True)
    for ax, k in zip(axes, ("1.0", "2.0")):
        pat = res["capacity"][k]["pattern"]
        xs = list(range(len(SWEEP)))
        for h in HYPOTHESES:
            ax.plot(xs, [pat[h][str(d)] for d in SWEEP], marker="o", label=h)
        ax.set_xticks(xs)
        ax.set_xticklabels([str(d) for d in SWEEP])
        ax.set_xlabel("probe delay after last conditioner completes (s)")
        ax.set_title(f"burst capacity = {k} x TPM", fontsize=9)
        ax.grid(alpha=0.25)
    axes[0].set_ylabel("predicted probe-throttle difference (M_hi - M_lo)")
    axes[0].legend(fontsize=7, frameon=False)
    fig.suptitle("SIMULATION — E1-L predicted signatures (not AWS data)", fontsize=10)
    fig.tight_layout()
    fig.savefig(OUT_P / "sim_e1l_signatures.png", dpi=150)
    plt.close(fig)
    # Fig S2: timing grid heatmaps
    durs = sorted({float(k.split("|")[0]) for k in res["timing"]})
    sprs = sorted({float(k.split("|")[1]) for k in res["timing"]})
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.6))
    for ax, key, title in ((axes[0], "H0_vs_H1", "H0 vs H1 separation"), (axes[1], "H1_vs_H2_bucket", "H1 vs H2_bucket separation")):
        z = [[res["timing"][f"{d}|{s}"][key] for s in sprs] for d in durs]
        im = ax.imshow(z, vmin=0, vmax=1, cmap="viridis", origin="lower", aspect="auto")
        ax.set_xticks(range(len(sprs)))
        ax.set_xticklabels([str(s) for s in sprs])
        ax.set_yticks(range(len(durs)))
        ax.set_yticklabels([str(d) for d in durs])
        ax.set_xlabel("burst dispatch spread (s)")
        ax.set_ylabel("request duration (s)")
        ax.set_title(title, fontsize=9)
        for i in range(len(durs)):
            for j in range(len(sprs)):
                ax.text(j, i, f"{z[i][j]:.2f}", ha="center", va="center", fontsize=7, color="w" if z[i][j] < 0.6 else "k")
    fig.colorbar(im, ax=axes, shrink=0.8, label="max predicted gap (MDE 0.19)")
    fig.suptitle("SIMULATION — separability vs dispatch speed and request duration", fontsize=10)
    fig.savefig(OUT_P / "sim_e1l_timing_grid.png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    # Fig S3: power
    fig, ax = plt.subplots(figsize=(5.5, 3.6))
    for h in HYPOTHESES:
        ax.plot(list(res["power"]), [res["power"][r][h] for r in res["power"]], marker="o", label=f"true = {h}")
    ax.set_xlabel("repetitions per (delay, arm)")
    ax.set_ylabel("P(correct pre-declared verdict)")
    ax.set_ylim(0, 1.02)
    ax.grid(alpha=0.25)
    ax.legend(fontsize=7, frameon=False)
    ax.set_title("SIMULATION — verdict power (between-trial SD 0.10)", fontsize=9)
    fig.tight_layout()
    fig.savefig(OUT_P / "sim_e1l_power.png", dpi=150)
    plt.close(fig)
    return res


if __name__ == "__main__":
    r = run_all()
    print(json.dumps({"power": r["power"],
                      "capacity_min_sep": {k: min(v["max_gap"] for v in c["pairs"].values()) for k, c in r["capacity"].items()},
                      "capacity_H0_vs_H1": {k: c["pairs"]["H0 vs H1"]["max_gap"] for k, c in r["capacity"].items()}}, indent=1))
