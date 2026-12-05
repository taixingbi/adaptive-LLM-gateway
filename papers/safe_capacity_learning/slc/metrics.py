"""Per-run metrics. Inputs are one run's request events and controller log.

Request-level samples are summarised within a run only. Cross-run statistics
(mean, sample SD) are computed in slc.aggregate over per-run values.
"""

from __future__ import annotations

from collections import defaultdict

from slc.workloads import Workload

from metrics import summarize  # noqa: E402  (shared analysis/metrics.py)

ADAPT_REJECT_THRESHOLD = 0.05


def jain_index(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    sq = sum(v * v for v in vals)
    if sq == 0:
        return 1.0
    return (sum(vals) ** 2) / (len(vals) * sq)


def per_tenant_goodput(requests: list[dict], exclude: set[str] | None = None) -> dict[str, float]:
    offered: dict[str, int] = defaultdict(int)
    good: dict[str, int] = defaultdict(int)
    for e in requests:
        tid = e.get("tenant_id")
        if exclude and tid in exclude:
            continue
        offered[tid] += 1
        if e.get("decision") == "ADMIT" and e.get("slo_met"):
            good[tid] += 1
    return {t: good[t] / n for t, n in offered.items() if n > 0}


def forwarded_rates(requests: list[dict]) -> tuple[float, float]:
    fwd = [e for e in requests if e.get("decision") == "ADMIT"]
    n = len(fwd)
    if n == 0:
        return 0.0, 0.0
    return (
        sum(1 for e in fwd if e.get("bedrock_429")) / n,
        sum(1 for e in fwd if e.get("bedrock_5xx")) / n,
    )


def capacity_at(trace: list[dict], t: float) -> float:
    value = trace[0]["capacity"]
    for row in trace:
        if row["t"] <= t + 1e-9:
            value = row["capacity"]
        else:
            break
    return value


def adaptation_times(workload: Workload, trace: list[dict], decisions: list[dict], c_max: float) -> dict:
    """Time from each segment start until C_hat covers that segment's demand.

    target = min(segment offered TPM, Cmax). A segment already covered at its
    start scores 0. A segment that never reaches target is censored at its
    length (counted in `adaptation_censored`). The run value is the mean over
    all segments, so every run has one and runs are comparable.
    """
    per_segment = []
    for seg in workload.segments:
        target = min(workload.segment_offered_tpm(seg), c_max)
        cap0 = capacity_at(trace, seg.start_s)
        needed = cap0 < target
        reached = None
        if not needed:
            reached = 0.0
        else:
            for row in trace:
                if seg.start_s < row["t"] <= seg.end_s and row["capacity"] >= target:
                    reached = row["t"] - seg.start_s
                    break
        low_reject = None
        for d in decisions:
            t_end = d.get("t", 0.0)
            if seg.start_s < t_end <= seg.end_s:
                rr = (d.get("stats") or {}).get("reject_rate")
                off = (d.get("stats") or {}).get("offered", 0)
                if off and rr is not None and rr < ADAPT_REJECT_THRESHOLD:
                    low_reject = t_end - seg.start_s
                    break
        per_segment.append(
            {
                "segment": seg.name,
                "target_tpm": target,
                "needed": needed,
                "time_to_cover_demand_s": reached if reached is not None else (seg.end_s - seg.start_s),
                "censored": needed and reached is None,
                "time_to_low_reject_s": low_reject,
            }
        )
    needed = [s for s in per_segment if s["needed"]]
    lows = [s["time_to_low_reject_s"] for s in per_segment if s["time_to_low_reject_s"] is not None]
    return {
        "segments": per_segment,
        "mean_time_to_cover_demand_s": (
            sum(s["time_to_cover_demand_s"] for s in per_segment) / len(per_segment) if per_segment else None
        ),
        "mean_time_to_low_reject_s": sum(lows) / len(lows) if lows else None,
        "adaptation_segments": len(needed),
        "adaptation_censored": sum(1 for s in needed if s["censored"]),
    }


def contraction_recovery(trace: list[dict], window: tuple[float, float] | None) -> dict:
    out = {"contract_20_s": None, "contract_50_s": None, "recover_90_s": None, "capacity_at_pressure": None}
    if not window:
        return out
    start, end = window
    ref = capacity_at(trace, start)
    out["capacity_at_pressure"] = ref
    for row in trace:
        if row["t"] < start:
            continue
        if out["contract_20_s"] is None and row["capacity"] <= 0.8 * ref:
            out["contract_20_s"] = row["t"] - start
        if out["contract_50_s"] is None and row["capacity"] <= 0.5 * ref:
            out["contract_50_s"] = row["t"] - start
    for row in trace:
        if row["t"] >= end and row["capacity"] >= 0.9 * ref:
            out["recover_90_s"] = row["t"] - end
            break
    return out


def safety_violations(decisions: list[dict], *, c_min: float, c_max: float, shield: dict, static: bool) -> dict:
    """Count decisions that broke a hard rule. Must be zero for every arm."""
    out_of_bounds = 0
    increase_under_pressure = 0
    for d in decisions:
        after, before = d.get("capacity_after"), d.get("capacity_before")
        if not static and (after < c_min - 1e-6 or after > c_max + 1e-6):
            out_of_bounds += 1
        s = d.get("stats") or {}
        hard = s.get("rate_429", 0) > shield["max_429_rate"] or s.get("rate_5xx", 0) > shield["max_5xx_rate"]
        if not static and hard and after > before + 1e-6:
            increase_under_pressure += 1
    return {
        "safety_violations": out_of_bounds + increase_under_pressure,
        "violations_out_of_bounds": out_of_bounds,
        "violations_increase_under_pressure": increase_under_pressure,
        "shield_overrides": sum(1 for d in decisions if d.get("shield_override")),
        "failsafe_actions": sum(1 for d in decisions if d.get("source") == "failsafe"),
    }


def reward_means(decisions: list[dict]) -> dict:
    keys = defaultdict(list)
    for d in decisions:
        for k, v in (d.get("reward") or {}).items():
            if v is not None:
                keys[k].append(v)
    return {f"reward_{k}_mean": sum(v) / len(v) for k, v in keys.items() if v}


def run_metrics(
    workload: Workload,
    requests: list[dict],
    decisions: list[dict],
    trace: list[dict],
    *,
    c_min: float,
    c_max: float,
    shield: dict,
    static: bool,
) -> dict:
    victim = {workload.victim} if workload.victim else None
    overall = summarize(requests)
    out: dict = {
        "overall": overall,
        "effective_slo_goodput": overall["effective_slo_goodput"],
        "conditional_slo_attainment": overall["conditional_slo_attainment"],
        "admission_rate": overall["admit_rate"],
        "reject_rate": overall["reject_rate"],
        "p50_ttft_ms": overall["p50_ttft_ms"],
        "p95_ttft_ms": overall["p95_ttft_ms"],
        "p99_ttft_ms": overall["p99_ttft_ms"],
        "provider_429_rate": overall["bedrock_429_rate"],
        "provider_5xx_rate": overall["bedrock_5xx_rate"],
        "p1_p99_ttft_ms": (overall.get("by_tier", {}).get("P1") or {}).get("p99_ttft_ms"),
        "jain_fairness": jain_index(list(per_tenant_goodput(requests).values())),
    }
    r429f, r5xxf = forwarded_rates(requests)
    out["provider_429_rate_forwarded"] = r429f
    out["provider_5xx_rate_forwarded"] = r5xxf
    if victim:
        others = summarize(requests, exclude_tenants=victim)
        out["non_victim"] = others
        out["victim_p99_ttft_ms"] = others["p99_ttft_ms"]
        out["victim_effective_slo_goodput"] = others["effective_slo_goodput"]
        out["victim_p1_p99_ttft_ms"] = (others.get("by_tier", {}).get("P1") or {}).get("p99_ttft_ms")
        out["jain_fairness_non_victim"] = jain_index(list(per_tenant_goodput(requests, victim).values()))
    adapt = adaptation_times(workload, trace, decisions, c_max)
    out["adaptation"] = adapt
    out["mean_time_to_cover_demand_s"] = adapt["mean_time_to_cover_demand_s"]
    out["mean_time_to_low_reject_s"] = adapt["mean_time_to_low_reject_s"]
    out["adaptation_censored"] = adapt["adaptation_censored"]
    out.update(contraction_recovery(trace, workload.pressure_window))
    out.update(safety_violations(decisions, c_min=c_min, c_max=c_max, shield=shield, static=static))
    out.update(reward_means(decisions))
    caps = [row["capacity"] for row in trace]
    out["capacity_mean"] = sum(caps) / len(caps) if caps else None
    out["capacity_final"] = caps[-1] if caps else None
    out["n_decisions"] = len(decisions)
    return out
