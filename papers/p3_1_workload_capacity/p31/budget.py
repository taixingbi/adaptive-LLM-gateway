"""Calibration and campaign estimates (expected and worst case), separately; daily-quota feasibility.

    python -m p31.budget            # prints the pre-approval estimate used in docs/BUDGET.md

Worst case = every output reaches max_tokens, every workload needs its A0 adjustment, and every sweep climbs to
the quota-safe ceiling and then needs a midpoint plus four confirmations there. The ledger guard (reused from
P3.0) refuses any step or session whose worst case would break a cap or the account's rolling-24 h headroom.
"""

from __future__ import annotations

import json
import sys

from p31.design import campaign_tokens, solve_measure_s
from p31.workload import WORKLOADS, load_config, quota_ceiling, ramp_offsets, ladder
from p3.budget import Ledger  # noqa: F401,E402  (reused, unmodified: measured usage per UTC day + accrued EC2)


def _tok(cfg: dict, w: str, n: float, out: str) -> tuple[float, float, float]:
    p = cfg["workloads"][w]
    pr = cfg["pricing_usd_per_million"]
    o = p["max_tokens"] if out == "worst" else p["output_target"]
    tin, tout = n * p["input_target"], n * o
    return tin, tout, tin / 1e6 * pr["input"] + tout / 1e6 * pr["output"]


def step_requests(cfg: dict, rate: float, steady_s: float) -> int:
    return len(ramp_offsets(rate, cfg["sweep"]["ramp_s"])) + round(rate * steady_s)


def calibration_estimate(cfg: dict) -> dict:
    sw, a0 = cfg["sweep"], cfg["workload_calibration"]
    out = {"per_workload": {}, "requests": 0, "tokens_expected": 0.0, "tokens_worst": 0.0, "usd_expected": 0.0,
           "usd_worst": 0.0, "steps": 0}
    for w in WORKLOADS:
        ceil = quota_ceiling(cfg, w)["rps"]
        lad = ladder(cfg, w)
        n_a0 = a0["requests"]
        n_lad = sum(step_requests(cfg, r, sw["steady_s"]) for r in lad)
        n_conf = step_requests(cfg, ceil, sw["steady_s_confirm"])
        exp_n = n_a0 + n_lad + sw["confirm_repeats"] * n_conf                       # climbs to the ceiling, confirms twice
        worst_n = n_a0 * (1 + a0["max_adjustments"]) + n_lad + (1 + 2 * sw["confirm_repeats"]) * n_conf
        ti, to, ue = _tok(cfg, w, exp_n, "expected")
        wi, wo, uw = _tok(cfg, w, worst_n, "worst")
        steps = len(lad) + 1 + 2 * sw["confirm_repeats"]
        out["per_workload"][w] = {"ceiling_rps": round(ceil, 2), "ladder": lad, "requests_expected": exp_n,
                                  "requests_worst": worst_n, "tokens_expected": ti + to, "tokens_worst": wi + wo,
                                  "usd_expected": ue, "usd_worst": uw, "steps_worst": steps}
        out["requests"] += worst_n
        out["tokens_expected"] += ti + to
        out["tokens_worst"] += wi + wo
        out["usd_expected"] += ue
        out["usd_worst"] += uw
        out["steps"] += steps
    out["sweep_hours_worst"] = out["steps"] * sw["step_period_s"] / 3600 + len(WORKLOADS) * 2 * a0["requests"] / a0["rate_rps"] / 3600
    return out


def ec2_usd(cfg: dict, running_h: float, wall_h: float) -> float:
    e = cfg["ec2"]
    return running_h * (e["usd_per_hour"] + e["ipv4_usd_per_hour"]) + e["ebs_gb"] * e["ebs_usd_per_gb_month"] * wall_h / 730


def estimate(cfg: dict) -> dict:
    cal = calibration_estimate(cfg)
    ceil = {w: quota_ceiling(cfg, w)["rps"] for w in WORKLOADS}
    scenarios = {}
    for name, f in (("C_ref = quota-safe ceiling (no boundary found)", 1.0), ("C_ref = 50% of ceiling", 0.5),
                    ("C_ref = 25% of ceiling", 0.25)):
        cref = {w: v * f for w, v in ceil.items()}
        sol = solve_measure_s(cfg, cref)
        t = sol.get("tokens") or campaign_tokens(cfg, cref, cfg["campaign"]["measure_s_min"])
        scenarios[name] = {"feasible": sol["feasible"], "measure_s": sol.get("measure_s"), "requests": t["requests"],
                           "tokens_expected": t["tokens_expected"], "tokens_worst": t["tokens_worst"],
                           "bedrock_usd_expected": t["bedrock_usd_expected"], "bedrock_usd_worst": t["bedrock_usd_worst"]}
    # token-feasible fallback (pre-registered branch C3): largest common scale s with M = 60 s
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if campaign_tokens(cfg, {w: v * mid for w, v in ceil.items()}, 60)["tokens_worst"] <= cfg["campaign"]["token_budget_worst"]:
            lo = mid
        else:
            hi = mid
    ec2 = {}
    for mode, camp_h in (("one_day", 24.0), ("two_day", 48.0)):
        running_h = 2 * 0.5 + cal["sweep_hours_worst"] + 0.5 + camp_h + 1.0 + 0.5   # 2 calibration days, re-setup, campaign, teardown
        wall_h = running_h + 2 * 24.0                                               # stopped during the two 24 h quota waits
        ec2[mode] = {"running_h": running_h, "wall_h": wall_h, "usd": ec2_usd(cfg, running_h, wall_h)}
    cw = (len(WORKLOADS) * 20 + 72) * 20 * cfg["cloudwatch_usd_per_metric"] + 0.05
    worst_campaign = max(s["bedrock_usd_worst"] for s in scenarios.values())
    two = solve_measure_s(cfg, ceil, "two_day")
    two_usd = two["tokens"]["bedrock_usd_worst"] if two["feasible"] else 0.0
    return {"calibration": cal, "campaign_scenarios": scenarios, "fallback_scale_at_60s": round(lo, 3),
            "two_day_at_ceiling": {"measure_s": two.get("measure_s"), "bedrock_usd_worst": two_usd,
                                   "tokens_worst": two["tokens"]["tokens_worst"] if two["feasible"] else None},
            "ec2": ec2, "cloudwatch_usd": cw,
            "total_usd_worst": cal["usd_worst"] + max(worst_campaign, two_usd) + ec2["two_day"]["usd"] + cw,
            "daily_quota": {"cross_model_per_day": cfg["applied_quotas"]["cross_model_tokens_per_day"],
                            "guard": cfg["applied_quotas"]["cross_model_tokens_per_day"] - cfg["safety"]["cross_model_headroom_tokens"],
                            "calibration_fits_one_day_worst": cal["tokens_worst"] <= cfg["applied_quotas"]["cross_model_tokens_per_day"]
                                                             - cfg["safety"]["cross_model_headroom_tokens"]}}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    print(json.dumps(estimate(load_config()), indent=1, default=lambda x: round(x, 4) if isinstance(x, float) else str(x)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
