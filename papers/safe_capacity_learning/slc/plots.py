"""Plots: C_hat over time with workload phases, and policy tradeoff bars."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

from slc.paths import PLOTS_DIR, RUNS_DIR, SUMMARIES_DIR

os.environ.setdefault("MPLCONFIGDIR", str(PLOTS_DIR / ".mplconfig"))
import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# Fixed colour per policy so every figure reads the same way.
POLICY_COLORS = {
    "static_c0": "#9e9e9e",
    "static_cmax": "#5f5f5f",
    "rule_based_adaptive": "#1f6fb4",
    "safe_contextual_bandit": "#d9661f",
    "safe_contextual_bandit_warm": "#8a3fa0",
}


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def capacity_plot(mode: str, campaign: str, scenario: str, seed: int, out_dir: Path | None = None) -> Path | None:
    base = RUNS_DIR / mode / campaign / scenario
    runs = sorted(base.glob(f"*/seed_{seed}/capacity_trace.csv"))
    if not runs:
        return None
    fig, (ax, axd) = plt.subplots(2, 1, figsize=(9, 5.2), sharex=True, gridspec_kw={"height_ratios": [3, 1.2]})
    phase_rows = _read_csv(runs[0].parent / "phase_trace.csv")
    # Phase shading + demand.
    last, start = None, 0.0
    shade = False
    for row in phase_rows + [{"t": phase_rows[-1]["t"], "phase": None}]:
        t = float(row["t"])
        if row["phase"] != last:
            if last is not None:
                if shade:
                    ax.axvspan(start, t, color="#000000", alpha=0.04, lw=0)
                ax.text((start + t) / 2, 1.0, last, transform=ax.get_xaxis_transform(), ha="center", va="bottom", fontsize=7)
                shade = not shade
            last, start = row["phase"], t
    ts = [float(r["t"]) for r in phase_rows]
    axd.step(ts, [float(r["offered_tpm"]) / 1e6 for r in phase_rows], where="post", color="#333333", lw=1, label="offered TPM")
    bg = [float(r.get("background_tpm") or 0) / 1e6 for r in phase_rows]
    if any(bg):
        axd.step(ts, bg, where="post", color="#b22222", lw=1, ls="--", label="provider background")
    axd.set_ylabel("M TPM")
    axd.legend(fontsize=7, frameon=False, loc="upper right")
    for path in runs:
        policy = path.parent.parent.name
        rows = _read_csv(path)
        ax.step(
            [float(r["t"]) for r in rows],
            [float(r["capacity"]) / 1e6 for r in rows],
            where="post",
            lw=1.6,
            color=POLICY_COLORS.get(policy, None),
            label=policy,
        )
    ax.set_ylabel("Ĉ (M TPM)")
    ax.set_title(f"{scenario} — seed {seed} ({mode}/{campaign})", fontsize=10, pad=14)
    ax.legend(fontsize=7, frameon=False, loc="upper left")
    ax.grid(alpha=0.2)
    axd.set_xlabel("time (s)")
    out_dir = out_dir or PLOTS_DIR / mode / campaign
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{scenario}_capacity_seed{seed}.png"
    fig.tight_layout()
    fig.savefig(out, dpi=140)
    plt.close(fig)
    return out


def tradeoff_plot(mode: str, campaign: str, scenario: str, out_dir: Path | None = None) -> Path | None:
    path = SUMMARIES_DIR / mode / campaign / "summary.json"
    if not path.exists():
        return None
    block = json.loads(path.read_text(encoding="utf-8")).get(scenario)
    if not block:
        return None
    metrics = [
        ("effective_slo_goodput", "Effective SLO goodput"),
        ("p1_p99_ttft_ms", "P1 P99 TTFT (ms)"),
        ("provider_429_rate_forwarded", "429 rate (forwarded)"),
        ("mean_time_to_cover_demand_s", "Adaptation time (s)"),
    ]
    policies = list(block)
    fig, axes = plt.subplots(1, len(metrics), figsize=(12, 3.2))
    for ax, (m, label) in zip(axes, metrics):
        means = [block[p]["metrics"][m]["mean"] or 0.0 for p in policies]
        sds = [block[p]["metrics"][m]["sd"] or 0.0 for p in policies]
        ax.bar(range(len(policies)), means, yerr=sds, capsize=3, color=[POLICY_COLORS.get(p, "#777") for p in policies])
        ax.set_xticks(range(len(policies)))
        ax.set_xticklabels([p.replace("_", "\n") for p in policies], fontsize=6)
        ax.set_title(label, fontsize=9)
        ax.grid(axis="y", alpha=0.2)
    fig.suptitle(f"{scenario} ({mode}/{campaign}) — mean ± sample SD over runs", fontsize=10)
    out_dir = out_dir or PLOTS_DIR / mode / campaign
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{scenario}_tradeoff.png"
    fig.tight_layout()
    fig.savefig(out, dpi=140)
    plt.close(fig)
    return out


def plot_campaign(mode: str, campaign: str, seed: int = 1) -> list[Path]:
    out = []
    for scenario_dir in sorted((RUNS_DIR / mode / campaign).iterdir()):
        if not scenario_dir.is_dir() or scenario_dir.name.startswith("_"):
            continue
        for fn in (capacity_plot(mode, campaign, scenario_dir.name, seed), tradeoff_plot(mode, campaign, scenario_dir.name)):
            if fn:
                out.append(fn)
    return out
