"""Aggregate per-run summaries into per-scenario tables.

Statistics are over runs (one value per run), never over pooled requests:
arithmetic mean and sample standard deviation (n-1). Per-run rows are always
written next to the aggregate. Only runs from one (mode, campaign) are ever
combined, so old and new runs cannot mix in a headline table.
"""

from __future__ import annotations

import csv
import json
import math
import operator
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

import yaml

from slc.paths import CONFIG_DIR, RUNS_DIR, SUMMARIES_DIR

HEADLINE_METRICS = (
    "effective_slo_goodput",
    "conditional_slo_attainment",
    "p99_ttft_ms",
    "p1_p99_ttft_ms",
    "admission_rate",
    "reject_rate",
    "provider_429_rate",
    "provider_429_rate_forwarded",
    "provider_5xx_rate",
    "provider_5xx_rate_forwarded",
    "mean_time_to_cover_demand_s",
    "mean_time_to_low_reject_s",
    "adaptation_censored",
    "contract_20_s",
    "contract_50_s",
    "recover_90_s",
    "jain_fairness",
    "victim_p99_ttft_ms",
    "victim_effective_slo_goodput",
    "safety_violations",
    "shield_overrides",
    "reward_total_mean",
    "regret_vs_best_static",
    "regret_vs_best_static_unconstrained",
    "capacity_mean",
)


def load_runs(mode: str, campaign: str, root: Path | None = None) -> list[dict]:
    base = (root or RUNS_DIR) / mode / campaign
    rows = []
    for path in sorted(base.glob("*/*/seed_*/summary.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        meta = doc["metadata"]
        if meta.get("campaign") != campaign or meta.get("mode") != mode:
            raise SystemExit(f"{path}: metadata campaign/mode mismatch; refusing to mix runs")
        rows.append(doc)
    return rows


def load_static_grid(mode: str, campaign: str, root: Path | None = None) -> list[dict]:
    base = (root or RUNS_DIR) / mode / campaign / "_static_grid"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/*/seed_*/summary.json"))]


def add_regret(rows: list[dict], grid: list[dict], max_429: float = 0.01) -> None:
    """regret = best static goodput (same scenario & seed, 429 rate <= max) - run goodput.

    The reference set is the static grid when present, else the static arms
    in the matrix (static_c0, static_cmax). Negative regret = beat best static.
    """
    ref: dict[tuple[str, int], float] = {}
    ref_any: dict[tuple[str, int], float] = {}
    pool = grid or [r for r in rows if r["metadata"]["controller"] == "static"]
    for r in pool:
        key = (r["metadata"]["scenario"], r["metadata"]["workload_seed"])
        ref_any[key] = max(ref_any.get(key, -1.0), r["effective_slo_goodput"])
        if r.get("provider_429_rate_forwarded", 0) > max_429:
            continue
        ref[key] = max(ref.get(key, -1.0), r["effective_slo_goodput"])
    for r in rows:
        key = (r["metadata"]["scenario"], r["metadata"]["workload_seed"])
        g = r["effective_slo_goodput"]
        # None when no static budget kept 429/fwd <= max_429 (e.g. provider overloaded by background).
        r["regret_vs_best_static"] = (ref[key] - g) if key in ref else None
        r["regret_vs_best_static_unconstrained"] = (ref_any[key] - g) if key in ref_any else None
        r["regret_reference"] = "static_grid" if grid else "static_arms"


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def aggregate(rows: list[dict]) -> dict:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["metadata"]["scenario"], r["metadata"]["policy"])].append(r)
    out: dict = defaultdict(dict)
    for (scenario, policy), runs in sorted(groups.items()):
        stats = {}
        for m in HEADLINE_METRICS:
            vals = [r.get(m) for r in runs]
            vals = [float(v) for v in vals if v is not None and not (isinstance(v, float) and math.isnan(v))]
            stats[m] = {
                "mean": mean(vals) if vals else None,
                "sd": stdev(vals) if len(vals) >= 2 else None,
                "n": len(vals),
            }
        out[scenario][policy] = {
            "n_runs": len(runs),
            "seeds": sorted(r["metadata"]["workload_seed"] for r in runs),
            "metrics": stats,
        }
    return dict(out)


def write_outputs(rows: list[dict], agg: dict, *, mode: str, campaign: str, dest: Path | None = None) -> list[Path]:
    dest = (dest or SUMMARIES_DIR) / mode / campaign
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    by_scenario: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_scenario[r["metadata"]["scenario"]].append(r)
    for scenario, runs in sorted(by_scenario.items()):
        per_run = dest / f"{scenario}_per_run.csv"
        with per_run.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["policy", "workload_seed", "policy_seed", "run_id", *HEADLINE_METRICS])
            for r in sorted(runs, key=lambda x: (x["metadata"]["policy"], x["metadata"]["workload_seed"])):
                m = r["metadata"]
                w.writerow([m["policy"], m["workload_seed"], m["policy_seed"], m["run_id"], *(_fmt(r.get(k)) for k in HEADLINE_METRICS)])
        written.append(per_run)
        summ = dest / f"{scenario}_summary.csv"
        with summ.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["policy", "n_runs", "metric", "mean", "sd", "n"])
            for policy, block in agg[scenario].items():
                for metric, s in block["metrics"].items():
                    w.writerow([policy, block["n_runs"], metric, _fmt(s["mean"]), _fmt(s["sd"]), s["n"]])
        written.append(summ)
        md = dest / f"{scenario}_summary.md"
        md.write_text(markdown_table(scenario, agg[scenario], mode=mode, campaign=campaign), encoding="utf-8")
        written.append(md)
    js = dest / "summary.json"
    js.write_text(json.dumps(agg, indent=2), encoding="utf-8")
    written.append(js)
    return written


MD_COLUMNS = (
    ("effective_slo_goodput", "Eff. goodput", 3),
    ("conditional_slo_attainment", "Cond. SLO", 3),
    ("p99_ttft_ms", "P99 TTFT ms", 0),
    ("p1_p99_ttft_ms", "P1 P99 ms", 0),
    ("reject_rate", "Reject", 3),
    ("provider_429_rate_forwarded", "429/fwd", 4),
    ("mean_time_to_cover_demand_s", "Adapt s", 1),
    ("regret_vs_best_static", "Regret", 3),
    ("safety_violations", "Safety viol.", 0),
)


def _cell(s: dict, digits: int) -> str:
    if s["mean"] is None:
        return "—"
    m = f"{s['mean']:.{digits}f}"
    return m if s["sd"] is None else f"{m}±{s['sd']:.{digits}f}"


def markdown_table(scenario: str, block: dict, *, mode: str, campaign: str) -> str:
    lines = [
        f"# {scenario} — {mode} / {campaign}",
        "",
        "Mean ± sample SD (n−1) over runs; requests are not pooled across runs.",
        "",
        "| Policy | n | " + " | ".join(c[1] for c in MD_COLUMNS) + " |",
        "|---|---:|" + "---:|" * len(MD_COLUMNS),
    ]
    for policy, b in block.items():
        cells = [_cell(b["metrics"][k], d) for k, _, d in MD_COLUMNS]
        lines.append(f"| {policy} | {b['n_runs']} | " + " | ".join(cells) + " |")
    if mode == "sim":
        lines += ["", "> Simulator output: validates the pipeline only. Not evidence about Bedrock."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Pre-declared win criteria
# ---------------------------------------------------------------------------
_OPS = {"<=": operator.le, ">=": operator.ge, "==": operator.eq}


def _eval_rule(rule: str, cand: float, ref: float) -> bool:
    # rule forms: "candidate <= reference * 0.8", "candidate >= reference - 0.02", "candidate == 0"
    lhs, op, *rhs = rule.split()
    if lhs != "candidate" or op not in _OPS:
        raise ValueError(f"bad rule {rule!r}")
    if len(rhs) == 1:
        value = ref if rhs[0] == "reference" else float(rhs[0])
    elif len(rhs) == 3 and rhs[0] == "reference" and rhs[1] in {"*", "+", "-"}:
        k = float(rhs[2])
        value = {"*": ref * k, "+": ref + k, "-": ref - k}[rhs[1]]
    else:
        raise ValueError(f"bad rule {rule!r}")
    return _OPS[op](cand, value)


def verdict(agg: dict, criteria_path: Path | None = None) -> dict:
    cfg = yaml.safe_load((criteria_path or CONFIG_DIR / "win_criteria.yaml").read_text(encoding="utf-8"))
    ref_name, cand_name = cfg["reference_policy"], cfg["candidate_policy"]
    out = {}
    for scenario, block in agg.items():
        if ref_name not in block or cand_name not in block:
            continue
        checks = {}
        for crit, spec in cfg["criteria"].items():
            c = block[cand_name]["metrics"].get(spec["metric"], {}).get("mean")
            r = block[ref_name]["metrics"].get(spec["metric"], {}).get("mean")
            if c is None or (r is None and "reference" in spec["rule"]):
                checks[crit] = {"pass": None, "candidate": c, "reference": r, "note": "metric unavailable"}
                continue
            checks[crit] = {"pass": _eval_rule(spec["rule"], c, r if r is not None else 0.0), "candidate": c, "reference": r, "rule": spec["rule"]}
        results = [v["pass"] for v in checks.values()]
        if any(p is False for p in results):
            label = "NO WIN"
        elif all(p is True for p in results):
            label = "WIN"
        else:
            label = "INCONCLUSIVE"
        out[scenario] = {"verdict": label, "checks": checks}
    return out


def verdict_markdown(v: dict, *, mode: str, campaign: str) -> str:
    lines = [f"# Pre-declared verdict — {mode} / {campaign}", ""]
    if mode == "sim":
        lines += ["> Simulator verdicts check the pipeline. They are not results.", ""]
    for scenario, block in v.items():
        lines.append(f"## {scenario}: **{block['verdict']}**")
        lines.append("")
        lines.append("| Criterion | Candidate | Reference | Rule | Pass |")
        lines.append("|---|---:|---:|---|---|")
        for crit, c in block["checks"].items():
            lines.append(f"| {crit} | {_fmt(c['candidate'])} | {_fmt(c['reference'])} | {c.get('rule', c.get('note', ''))} | {c['pass']} |")
        lines.append("")
    return "\n".join(lines)


def summarize_campaign(mode: str, campaign: str, *, root: Path | None = None, dest: Path | None = None) -> tuple[dict, dict, list[Path]]:
    rows = load_runs(mode, campaign, root)
    if not rows:
        raise SystemExit(f"no runs under {(root or RUNS_DIR) / mode / campaign}")
    add_regret(rows, load_static_grid(mode, campaign, root))
    agg = aggregate(rows)
    files = write_outputs(rows, agg, mode=mode, campaign=campaign, dest=dest)
    v = verdict(agg)
    out_dir = (dest or SUMMARIES_DIR) / mode / campaign
    (out_dir / "verdict.json").write_text(json.dumps(v, indent=2, default=str), encoding="utf-8")
    (out_dir / "verdict.md").write_text(verdict_markdown(v, mode=mode, campaign=campaign), encoding="utf-8")
    files += [out_dir / "verdict.json", out_dir / "verdict.md"]
    return agg, v, files
