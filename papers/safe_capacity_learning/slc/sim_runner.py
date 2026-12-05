"""Run the experiment matrix in the offline simulator (no AWS calls)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from slc import policies as pol
from slc.metadata import build_metadata
from slc.metrics import run_metrics
from slc.paths import RUNS_DIR
from slc.simulator import GatewaySimConfig, ProviderConfig, simulate
from slc.workloads import Workload, generate_arrivals, load_workload

TARGET_REGION = "us-east-1"  # standardized 2026-12-05 (was us-east-2); historical sim metadata unchanged
TARGET_MODEL = "us.amazon.nova-micro-v1:0"
STATIC_GRID = (50_000, 100_000, 200_000, 400_000, 800_000, 1_200_000, 1_600_000, 2_000_000)


def policy_seed_for(rep: int) -> int:
    """Policy seed stream, independent of the workload seed (= rep)."""
    return 10_000 + int(rep)


def run_dir(campaign: str, scenario: str, policy: str, seed: int, mode: str = "sim") -> Path:
    return RUNS_DIR / mode / campaign / scenario / policy / f"seed_{seed}"


def write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    keys = list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def _sim_configs(workload: Workload) -> tuple[ProviderConfig, GatewaySimConfig]:
    sim = pol.load_yaml("simulator.yaml")
    provider = {**sim["provider"], **(workload.provider or {})}
    return ProviderConfig.from_dict(provider), GatewaySimConfig(**sim["gateway"])


def static_spec(budget: int) -> pol.PolicySpec:
    return pol.PolicySpec(
        name=f"static_{budget // 1000}k",
        controller="static",
        gateway_policy="slo-aware",
        platform_tpm_budget=budget,
        budget=budget,
    )


def run_one(
    workload_name: str,
    spec: pol.PolicySpec,
    seed: int,
    *,
    campaign: str,
    warm_state: dict | None = None,
    out_root: Path | None = None,
    write: bool = True,
) -> dict:
    workload = load_workload(workload_name, seed=seed)
    psec = policy_seed_for(seed)
    controller = pol.build_controller(spec, policy_seed=psec, warm_state=warm_state)
    provider_cfg, gw_cfg = _sim_configs(workload)
    cfg = pol.controller_config()
    result = simulate(
        workload,
        controller,
        gateway_policy=spec.gateway_policy,
        initial_capacity=pol.initial_capacity(spec),
        provider_cfg=provider_cfg,
        gateway_cfg=gw_cfg,
        sim_seed=seed,
        window_s=float(cfg["control_window_s"]),
    )
    b = cfg["bounds"]
    summary = run_metrics(
        workload,
        result.requests,
        result.decisions,
        result.capacity_trace,
        c_min=float(b["c_min"]),
        c_max=float(b["c_max"]),
        shield=cfg["shield"],
        static=spec.controller == "static",
    )
    run_id = f"sim-{campaign}-{workload.name}-{spec.name}-seed{seed}"
    meta = build_metadata(
        run_id=run_id,
        mode="sim",
        campaign=campaign,
        scenario=workload.name,
        workload_family=workload.family,
        policy=spec.name,
        controller=spec.controller,
        gateway_policy=spec.gateway_policy,
        workload_seed=seed,
        policy_seed=psec,
        sim_seed=seed,
        aws_region=TARGET_REGION,
        model_id=TARGET_MODEL,
        backend="simulator",
        workload_fingerprint=workload.fingerprint(),
        warm_start=spec.warm_start,
        duration_s=workload.duration_s,
        n_requests=len(result.requests),
        n_decisions=len(result.decisions),
    )
    summary_doc = {"metadata": meta, **summary}
    if write:
        dest = (out_root or RUNS_DIR / "sim" / campaign) / workload.name / spec.name / f"seed_{seed}"
        dest.mkdir(parents=True, exist_ok=True)
        write_jsonl(dest / "requests.jsonl", result.requests)
        write_jsonl(dest / "controller.jsonl", result.decisions)
        write_csv(dest / "capacity_trace.csv", result.capacity_trace)
        write_csv(dest / "phase_trace.csv", result.phase_trace)
        (dest / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        (dest / "summary.json").write_text(json.dumps(summary_doc, indent=2, default=str), encoding="utf-8")
    return summary_doc


def train_warm_state(spec: pol.PolicySpec, *, campaign: str) -> dict:
    """Train the bandit across training seeds (disjoint from eval seeds)."""
    ws = spec.warm_start or {}
    train_seeds = [int(s) for s in ws["train_seeds"]]
    workload_name = ws["workload"]
    controller = pol.build_controller(spec, policy_seed=int(ws.get("policy_seed", 9001)))
    provider_cfg = gw_cfg = None
    cfg = pol.controller_config()
    for seed in train_seeds:
        workload = load_workload(workload_name, seed=seed)
        provider_cfg, gw_cfg = _sim_configs(workload)
        controller.reset(keep_model=True)
        simulate(
            workload,
            controller,
            gateway_policy=spec.gateway_policy,
            initial_capacity=pol.bounds().c0,
            provider_cfg=provider_cfg,
            gateway_cfg=gw_cfg,
            sim_seed=seed,
            window_s=float(cfg["control_window_s"]),
        )
    state = controller.to_state()
    dest = RUNS_DIR / "sim" / campaign / "_warm" / f"{spec.name}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"train_seeds": train_seeds, "workload": workload_name, "state": state}), encoding="utf-8")
    return state


def run_matrix(
    workloads: list[str],
    policy_names: list[str],
    seeds: list[int],
    *,
    campaign: str,
    static_grid: bool = False,
    log=print,
) -> list[dict]:
    eval_seeds = set(seeds)
    rows = []
    warm_cache: dict[str, dict] = {}
    for name in policy_names:
        spec = pol.load_policy(name)
        if spec.warm_start:
            overlap = eval_seeds & {int(s) for s in spec.warm_start["train_seeds"]}
            if overlap:
                raise SystemExit(f"{name}: training seeds overlap evaluation seeds {sorted(overlap)}")
            log(f"training warm state for {name} on {spec.warm_start['workload']} seeds {spec.warm_start['train_seeds']}")
            warm_cache[name] = train_warm_state(spec, campaign=campaign)
    for wl in workloads:
        for name in policy_names:
            spec = pol.load_policy(name)
            for seed in seeds:
                doc = run_one(wl, spec, seed, campaign=campaign, warm_state=warm_cache.get(name))
                rows.append(doc)
                log(
                    f"{wl:28s} {name:30s} seed={seed} goodput={doc['effective_slo_goodput']:.3f} "
                    f"429f={doc['provider_429_rate_forwarded']:.4f} p99={doc['p99_ttft_ms']} "
                    f"viol={doc['safety_violations']} shield={doc['shield_overrides']}"
                )
        if static_grid:
            for budget in STATIC_GRID:
                for seed in seeds:
                    spec = static_spec(budget)
                    root = RUNS_DIR / "sim" / campaign / "_static_grid"
                    rows.append(run_one(wl, spec, seed, campaign=campaign, out_root=root))
    return rows


def arrivals_fingerprint(workload_name: str, seed: int) -> str:
    """Hash of the arrival list. Same for every policy at a given seed."""
    import hashlib

    wl = load_workload(workload_name, seed=seed)
    h = hashlib.sha256()
    for a in generate_arrivals(wl):
        h.update(f"{a.t:.6f}|{a.tenant_id}|{a.input_tokens}|{a.max_tokens}\n".encode())
    return h.hexdigest()[:16]
