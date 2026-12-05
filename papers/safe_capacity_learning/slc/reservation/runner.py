"""E1 matched experiment runner: plan, dry run, smoke, formal run.

Only `smoke(..., execute=True)` and `run_e1(..., execute=True)` touch AWS.
Both require a fresh E0 record; the formal run also requires the quota and
pricing assumptions in the config to have been replaced by verified values.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from slc.metadata import git_state
from slc.paths import CONFIG_DIR, PAPER_DIR, PLOTS_DIR, RUNS_DIR, SUMMARIES_DIR
from slc.reservation import analysis as an
from slc.reservation.client import Guard, GuardLimits
from slc.reservation.fake import FakeProviderConfig, simulate_open_loop
from slc.reservation.prompts import estimate_tokens, prompt_set
from slc.reservation.quota import run_cost_usd
from slc.reservation.schedule import block_order, poisson_schedule

CONFIG = CONFIG_DIR / "reservation_e1.yaml"


def load_config(path: Path | None = None) -> dict:
    return yaml.safe_load((path or CONFIG).read_text(encoding="utf-8"))


def config_hash(path: Path | None = None) -> str:
    return hashlib.sha256((path or CONFIG).read_bytes()).hexdigest()[:16]


@dataclass
class PlannedRun:
    order: int
    sweep: str  # rate | concurrency
    level: str  # e.g. rpm0.5 or c32
    rpm: float | None
    concurrency: int | None
    treatment: str
    max_tokens: int
    rep: int
    schedule_seed: str
    est_requests: float
    est_input_tokens: float
    est_output_tokens: float
    est_reserved_tokens: float
    est_cost_usd: float
    rpm_cap: float | None = None  # independent arrival-rate limit (closed loop)

    def run_dir(self, root: Path) -> Path:
        return root / self.sweep / self.level / self.treatment / f"rep_{self.rep}"


def plan_e1(cfg: dict, *, quota_rpm: float, latency_s: float | None = None, sweeps=("rate", "concurrency")) -> list[PlannedRun]:
    from slc.reservation.client import quota_aware_concurrency

    d, p, pr = cfg["design"], cfg["prompt"], cfg["pricing_assumptions"]
    latency_s = latency_s or d["concurrency_sweep"]["planned_latency_s"]
    treatments = list(cfg["treatments"])
    levels: list[tuple[str, str, float | None, int | None]] = []
    if "rate" in sweeps:
        for f in d["rate_sweep"]["rpm_fraction_of_quota"]:
            levels.append(("rate", f"rpm{f:g}", f * quota_rpm, None))
    if "concurrency" in sweeps:
        for row in quota_aware_concurrency(rpm_quota=quota_rpm, latency_s=latency_s,
                                           rpm_fractions=d["concurrency_sweep"]["rpm_fraction_of_quota"]):
            levels.append(("concurrency", f"c{row['concurrency']}@{row['rpm_fraction']:g}", row["rate_cap_rpm"], row["concurrency"]))
    runs: list[PlannedRun] = []
    order = 0
    for rep in range(1, d["repetitions"] + 1):
        for sweep, level, rpm, conc in levels:
            for t in block_order(treatments, seed=d["block_order_seed"], sweep=sweep, level=level, rep=rep):
                mt = cfg["treatments"][t]["max_tokens"]
                eff_rpm = rpm  # closed loop is capped at this rate by the limiter
                cost = run_cost_usd(eff_rpm, d["run_duration_s"], p["target_input_tokens"], p["target_output_tokens"], pr)
                runs.append(
                    PlannedRun(
                        order=order, sweep=sweep, level=level, rpm=rpm, concurrency=conc, treatment=t, max_tokens=mt,
                        rep=rep, schedule_seed=f"{d['arrival_seed']}:{sweep}:{level}:{rep}",
                        est_requests=cost["requests"], est_input_tokens=cost["input_tokens"],
                        est_output_tokens=cost["output_tokens"],
                        est_reserved_tokens=cost["requests"] * (p["target_input_tokens"] + mt),
                        est_cost_usd=cost["cost_usd"],
                        rpm_cap=rpm if sweep == "concurrency" else None,
                    )
                )
                order += 1
    return runs


def check_plan(cfg: dict, runs: list[PlannedRun], *, tokens_per_day: float) -> list[str]:
    """Guardrail violations of a plan (empty = OK)."""
    g = cfg["guardrails"]
    issues = []
    for r in runs:
        if r.est_requests > g["max_requests_per_run"]:
            issues.append(f"run {r.order} ({r.level}/{r.treatment}): {r.est_requests:.0f} requests > max_requests_per_run")
        if r.est_reserved_tokens > g["max_reserved_tokens_per_run"]:
            issues.append(f"run {r.order}: reserved {r.est_reserved_tokens:.3g} > max_reserved_tokens_per_run")
        if r.est_cost_usd > g["max_estimated_cost_usd_per_run"]:
            issues.append(f"run {r.order}: ${r.est_cost_usd:.2f} > max_estimated_cost_usd_per_run")
    total_req = sum(r.est_requests for r in runs)
    total_cost = sum(r.est_cost_usd for r in runs)
    total_tokens = sum(r.est_input_tokens + r.est_output_tokens for r in runs)
    if total_req > g["max_requests_per_campaign"]:
        issues.append(f"campaign requests {total_req:.0f} > max_requests_per_campaign")
    if total_cost > g["max_estimated_cost_usd_per_campaign"]:
        issues.append(f"campaign cost ${total_cost:.2f} > max_estimated_cost_usd_per_campaign")
    if total_tokens > g["max_daily_tokens_fraction"] * tokens_per_day:
        issues.append(f"campaign tokens {total_tokens:.3g} > {g['max_daily_tokens_fraction']} x tokens/day; split across days")
    if cfg["design"]["run_duration_s"] > g["max_run_duration_s"]:
        issues.append("run_duration_s > max_run_duration_s")
    return issues


def plan_totals(cfg: dict, runs: list[PlannedRun]) -> dict:
    d = cfg["design"]
    return {
        "runs": len(runs),
        "requests": sum(r.est_requests for r in runs),
        "input_tokens": sum(r.est_input_tokens for r in runs),
        "output_tokens": sum(r.est_output_tokens for r in runs),
        "reserved_tokens": sum(r.est_reserved_tokens for r in runs),
        "cost_usd": sum(r.est_cost_usd for r in runs),
        "wall_clock_h": len(runs) * (d["run_duration_s"] + d["cooldown_s"]) / 3600.0,
        "pricing_verified": cfg["pricing_assumptions"]["verified"],
        "quota_verified": cfg["quota_assumptions"]["verified"],
    }


# ---------------------------------------------------------------------------
# Dry run (synthetic provider; open-loop rate sweep)
# ---------------------------------------------------------------------------
def dry_run(cfg: dict, *, quota_models=("none", "window", "inflight"), quota_rpm: float = 4000.0,
            campaign: str = "dry-run", root: Path | None = None) -> dict:
    root = root or RUNS_DIR / "reservation" / "synthetic" / campaign
    d = cfg["design"]
    prompts = prompt_set(cfg["prompt"]["n_prompts"])
    inputs = [cfg["prompt"]["target_input_tokens"]] * len(prompts)
    plan = [r for r in plan_e1(cfg, quota_rpm=quota_rpm, sweeps=("rate",))]
    results = {}
    for qm in quota_models:
        fcfg = FakeProviderConfig(quota_model=qm, quota_tpm=float(cfg["quota_assumptions"]["tpm"]),
                                  output_mean=cfg["prompt"]["target_output_tokens"])
        runs, events_all = [], []
        for r in plan:
            arrivals = poisson_schedule(rpm=r.rpm, duration_s=d["run_duration_s"], seed=r.schedule_seed,
                                        n_prompts=len(prompts))
            events = simulate_open_loop(arrivals, input_tokens=inputs, max_tokens=r.max_tokens, cfg=fcfg,
                                        seed=f"{qm}:{r.schedule_seed}:{r.treatment}",
                                        burndown_rate=cfg["target"]["burndown_rate"],
                                        meta={"sweep": r.sweep, "level": r.level, "treatment": r.treatment, "rep": r.rep})
            summary = an.summarize_run(events, warmup_s=d["warmup_s"], duration_s=d["run_duration_s"])
            out = r.run_dir(root / qm)
            _write_run(out, events, summary, _metadata(cfg, r, mode="synthetic", campaign=campaign, extra={"quota_model": qm}))
            runs.append({"sweep": r.sweep, "level": r.level, "treatment": r.treatment, "rep": r.rep, "summary": summary})
            events_all.append(events)
        results[qm] = analyse(cfg, runs, events_all, label=f"synthetic/{campaign}/{qm}",
                              quota_tpm=float(cfg["quota_assumptions"]["tpm"]), title_suffix=f" (SYNTHETIC: {qm} model)")
    return results


def analyse(cfg: dict, runs: list[dict], events_all: list[list[dict]], *, label: str, quota_tpm: float,
            title_suffix: str = "") -> dict:
    agg = an.aggregate(runs)
    pv = an.paired_vs_a(runs)
    flags = []
    blocks: dict[tuple, dict] = {}
    for r in runs:
        blocks.setdefault((r["sweep"], r["level"], r["rep"]), {})[r["treatment"]] = r["summary"]
    for key, block in blocks.items():
        v = an.validity(block, cfg)
        flags += [f"{key}: {f}" for f in v["flags"]]
    concl = an.conclude(runs, pv, quota_tpm=quota_tpm, sensitivity=cfg["validity"]["sensitivity"], validity_flags=flags)
    out_dir = SUMMARIES_DIR / "reservation" / label
    an.write_json(out_dir / "aggregate.json", agg)
    an.write_json(out_dir / "paired_vs_A.json", pv)
    an.write_json(out_dir / "conclusion.json", concl)
    an.write_json(out_dir / "per_run.json", runs)
    plots = an.make_plots(agg, events_all, PLOTS_DIR / "reservation" / label, title_suffix=title_suffix)
    return {"conclusion": concl, "summaries": str(out_dir), "plots": [str(p) for p in plots]}


def _metadata(cfg: dict, r: PlannedRun, *, mode: str, campaign: str, extra: dict | None = None) -> dict:
    commit, dirty = git_state()
    return {
        "experiment": "E1", "mode": mode, "campaign": campaign, "git_commit": commit, "git_dirty": dirty,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(), "region": cfg["target"]["region"],
        "model_id": cfg["target"]["model_id"], "config_sha256": config_hash(), "plan": r.__dict__,
        "quota_assumptions": cfg["quota_assumptions"], "pricing_assumptions": cfg["pricing_assumptions"],
        **(extra or {}),
    }


def _write_run(out: Path, events: list[dict], summary: dict, meta: dict) -> None:
    if (out / "summary.json").exists() and meta["mode"] == "aws":
        raise SystemExit(f"{out} already has results; use a new campaign (historical data is never overwritten)")
    out.mkdir(parents=True, exist_ok=True)
    with (out / "requests.jsonl").open("w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, default=str) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out / "metadata.json").write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")


# ---------------------------------------------------------------------------
# Real AWS (guarded)
# ---------------------------------------------------------------------------
def guard_for(cfg: dict, *, max_requests: int, max_reserved: float, max_cost: float, max_duration: float) -> Guard:
    g, pr = cfg["guardrails"], cfg["pricing_assumptions"]
    return Guard(GuardLimits(
        max_requests=max_requests, max_reserved_tokens=max_reserved, max_cost_usd=max_cost, max_duration_s=max_duration,
        input_per_million=pr["input_per_million"], output_per_million=pr["output_per_million"],
        stop_file=PAPER_DIR / g["emergency_stop_file"], abort_if_throttle_rate_over=g["abort_if_throttle_rate_over"],
    ))


def require_verified(cfg: dict) -> None:
    if not cfg["quota_assumptions"]["verified"]:
        raise SystemExit("quota_assumptions.verified is false: copy E0's Service Quotas values into reservation_e1.yaml first")
    if not cfg["pricing_assumptions"]["verified"]:
        raise SystemExit("pricing_assumptions.verified is false: copy E0's pricing values into reservation_e1.yaml first")


def smoke(cfg: dict, *, campaign: str, execute: bool, per_treatment: int = 8) -> dict:  # pragma: no cover - AWS
    """Sequential calibration calls: measures real input/output tokens and stop reasons."""
    if not execute:
        print(f"# E1 smoke (NOT executed): {per_treatment} sequential requests x {len(cfg['treatments'])} treatments "
              f"= {per_treatment * len(cfg['treatments'])} calls, about "
              f"{per_treatment * len(cfg['treatments']) * 700:,} tokens")
        return {"status": "not_run"}
    from slc.reservation.client import invoke_stream, make_bedrock_client
    from slc.reservation.readiness import require_ready

    require_ready()
    t, c = cfg["target"], cfg["design"]["client"]
    client = make_bedrock_client(t["region"], max_workers=4, connect_timeout_s=c["connect_timeout_s"], read_timeout_s=c["read_timeout_s"])
    prompts = prompt_set(cfg["prompt"]["n_prompts"])
    guard = guard_for(cfg, max_requests=per_treatment * len(cfg["treatments"]), max_reserved=1e6, max_cost=0.10, max_duration=600)
    root = RUNS_DIR / "reservation" / "aws" / campaign / "smoke"
    out = {}
    for name, tr in cfg["treatments"].items():
        events = []
        for i in range(per_treatment):
            if not guard.admit(cfg["prompt"]["target_input_tokens"] + tr["max_tokens"], 500, 100):
                break
            ev = invoke_stream(client, model_id=t["model_id"], prompt=prompts[i % len(prompts)], max_tokens=tr["max_tokens"],
                               inference_config=t["inference_config"], burndown_rate=t["burndown_rate"],
                               meta={"treatment": name, "seq": i, "prompt_index": i % len(prompts), "scheduled_t": 0.0,
                                     "planned_input_tokens": estimate_tokens(prompts[i % len(prompts)])})
            guard.record_outcome(ev)
            events.append(ev)
            if guard.daily_quota_hit:
                raise SystemExit("Too many tokens per day during smoke; stopped. Do not retry.")
        summary = an.summarize_run(events, warmup_s=0, duration_s=1e9)
        dest = root / name
        dest.mkdir(parents=True, exist_ok=True)
        with (dest / "requests.jsonl").open("w") as fh:
            for e in events:
                fh.write(json.dumps(e, default=str) + "\n")
        (dest / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
        out[name] = {k: summary[k] for k in ("mean_input_tokens", "mean_output_tokens", "truncation_rate", "stop_reasons", "p50_ttft_ms")}
    print(json.dumps(out, indent=2, default=str))
    return out


def run_e1(cfg: dict, *, campaign: str, execute: bool, sweeps=("rate", "concurrency")) -> None:  # pragma: no cover - AWS
    from slc.reservation.client import make_bedrock_client, run_closed_loop, run_open_loop
    from slc.reservation.cloudwatch import CloudWatchCollector
    from slc.reservation.readiness import require_ready

    q = cfg["quota_assumptions"]
    runs = plan_e1(cfg, quota_rpm=float(q["rpm"]), sweeps=sweeps)
    issues = check_plan(cfg, runs, tokens_per_day=float(q["tokens_per_day"]))
    print(json.dumps(plan_totals(cfg, runs), indent=2))
    if issues:
        raise SystemExit("plan violates guardrails:\n  " + "\n  ".join(issues))
    if not execute:
        print("Not executed: add --execute after approval.")
        return
    require_verified(cfg)
    require_ready()
    import boto3

    t, d, c, g = cfg["target"], cfg["design"], cfg["design"]["client"], cfg["guardrails"]
    client = make_bedrock_client(t["region"], max_workers=c["max_workers"], connect_timeout_s=c["connect_timeout_s"], read_timeout_s=c["read_timeout_s"])
    cw = boto3.client("cloudwatch", region_name=t["region"])
    prompts = prompt_set(cfg["prompt"]["n_prompts"])
    root = RUNS_DIR / "reservation" / "aws" / campaign
    for r in runs:
        dest = r.run_dir(root)
        if (dest / "summary.json").exists():
            print(f"skip existing {dest}")
            continue
        guard = guard_for(cfg, max_requests=g["max_requests_per_run"], max_reserved=g["max_reserved_tokens_per_run"],
                          max_cost=g["max_estimated_cost_usd_per_run"], max_duration=g["max_run_duration_s"])
        started = datetime.now(timezone.utc)
        common = dict(prompts=prompts, planned_input_tokens=cfg["prompt"]["target_input_tokens"],
                      planned_output_tokens=cfg["prompt"]["target_output_tokens"], max_tokens=r.max_tokens,
                      model_id=t["model_id"], inference_config=t["inference_config"], burndown_rate=t["burndown_rate"],
                      guard=guard, meta={"sweep": r.sweep, "level": r.level, "treatment": r.treatment, "rep": r.rep})
        if r.sweep == "rate":
            arrivals = poisson_schedule(rpm=r.rpm, duration_s=d["run_duration_s"], seed=r.schedule_seed, n_prompts=len(prompts))
            events = run_open_loop(client, arrivals, max_workers=c["max_workers"], **common)
        else:
            events = run_closed_loop(client, concurrency=r.concurrency, duration_s=d["run_duration_s"],
                                     rate_limit_rpm=r.rpm_cap, **common)
        summary = an.summarize_run(events, warmup_s=d["warmup_s"], duration_s=d["run_duration_s"])
        summary["guard_stopped_reason"] = guard.stopped_reason
        _write_run(dest, events, summary, _metadata(cfg, r, mode="aws", campaign=campaign))
        time.sleep(d["cooldown_s"])
        CloudWatchCollector(cw, t["model_id"], dest / "cloudwatch.jsonl").fetch(started - timedelta(minutes=2), datetime.now(timezone.utc))
        if guard.daily_quota_hit:
            (root / "QUOTA_BLOCKED").write_text("Too many tokens per day; campaign stopped\n")
            raise SystemExit("daily token quota exhausted; campaign stopped (no retry)")
        if guard.stopped_reason in {"emergency-stop-file", "max-estimated-cost"}:
            raise SystemExit(f"campaign stopped: {guard.stopped_reason}")
