"""P3.1-A capacity calibration: step summaries, step classification and the bounded sweep decision (pure; tested).

One workload at a time. Each step = 10 s linear ramp + steady phase at a fixed offered rate; only the steady
phase is analysed. Ladder: 0.5, 1, 2, 4 RPS, then x1.4, ending exactly at the quota-safe ceiling (80% of RPM
and of TPM under the conservative reservation model). Never above the ceiling, never above a rate that
produced a 429.

Step status (in this order):
    client_invalid      client gate failed (dispatch lag, CPU, cap skips, client-provider gap): not a provider result
    throttled_quota     any 429 whose message names tokens or requests per minute / per day
    throttled_unknown   any 429 with another message
    fail_performance    SLO attainment < 95%, or > 1% of sent requests failed, or < 97% of offered requests sent
    pass

Decision: climb the ladder while steps pass. At the first non-pass rate r_f (last pass r_p), test the midpoint
(r_p + r_f) / 2 once; the candidate is the midpoint if it passed, else r_p. The candidate must then pass
`confirm_repeats` more times; a failed confirmation moves the candidate to the next lower passing rate.
If every ladder step passes up to the ceiling, the ceiling is confirmed the same way and reported as a LOWER
BOUND on capacity ("quota-safe ceiling"), never as a saturation point.
"""

from __future__ import annotations

import numpy as np

from p31 import paths  # noqa: F401
from p3.analysis import _pct, slo_met  # noqa: E402  (reused)

LIMIT_OF = {"fail_performance": "performance", "throttled_quota": "quota (429)",
            "throttled_unknown": "provider throttling (cause not stated)", "client_invalid": "client (lower bound)"}


def step_summary(events: list[dict], samples: list[dict], *, slo: dict, rate: float, steady_s: float,
                 phase: str = "measure") -> dict:
    """Aggregate of the steady phase of one step or session. Ramp rows are ignored."""
    ev = [e for e in events if e.get("phase") == phase]
    sent = [e for e in ev if not e.get("cap_skipped")]
    ok = [e for e in sent if e.get("success")]
    n_sched = int(round(rate * steady_s))
    met = [e for e in sent if slo_met(e, slo)]
    causes: dict[str, int] = {}
    for e in sent:
        if e.get("http_status") == 429:
            c = e.get("throttle_cause") or "unknown"
            causes[c] = causes.get(c, 0) + 1
    n429 = sum(causes.values())
    n503 = sum(1 for e in sent if e.get("http_status") == 503)
    gaps = [e["e2e_ms"] - e["provider_latency_ms"] for e in ok if e.get("provider_latency_ms") and e.get("e2e_ms")]
    cpu = [s["cpu_cores"] for s in samples if s.get("cpu_cores") is not None]
    by_worker: dict[int, list[float]] = {}
    for s in samples:
        if s.get("cpu_cores") is not None:
            by_worker.setdefault(s.get("worker", 0), []).append(s["cpu_cores"])
    inflight = [e.get("in_flight_at_start") for e in sent if e.get("in_flight_at_start") is not None]
    e2e_ok = [e["e2e_ms"] for e in ok if e.get("e2e_ms") is not None]
    return {
        "rate": rate, "steady_s": steady_s, "n_scheduled": n_sched, "n_sent": len(sent), "n_ok": len(ok),
        "n_cap_skipped": sum(1 for e in ev if e.get("cap_skipped")),
        "achieved_ratio": len(sent) / n_sched if n_sched else None,
        "error_share": (len(sent) - len(ok)) / len(sent) if sent else None,
        "n_429": n429, "n_429_by_cause": causes, "n_503": n503,
        "n_other_error": len(sent) - len(ok) - n429 - n503,
        "slo_attainment": len(met) / len(sent) if sent else None,
        "goodput_rps": len(met) / steady_s if steady_s else None,
        "ttft_ms": _pct([e.get("ttft_ms") for e in ok]), "tpot_ms": _pct([e.get("tpot_ms") for e in ok]),
        "e2e_ms": _pct([e.get("e2e_ms") for e in ok]),
        "input_tokens_mean": float(np.mean([e["input_tokens"] for e in ok if e.get("input_tokens")])) if ok else None,
        "output_tokens": _pct([e.get("output_tokens") for e in ok]),
        "output_tokens_mean": float(np.mean([e["output_tokens"] for e in ok if e.get("output_tokens") is not None])) if ok else None,
        "concurrency_mean": float(np.mean(inflight)) if inflight else None,
        "concurrency_max": max(inflight) if inflight else None,
        "littles_law_concurrency": rate * float(np.mean(e2e_ok)) / 1000 if e2e_ok else None,
        "client": {"dispatch_lag_p99_ms": _pct([e.get("dispatch_lag_ms") for e in sent])["p99"],
                   "worker_cpu_p95_cores": max((float(np.percentile(v, 95)) for v in by_worker.values()), default=None),
                   "cpu_cores_mean_total": float(np.mean(cpu)) * max(1, len(by_worker)) if cpu else None,
                   "client_provider_gap_p50_ms": float(np.median(gaps)) if gaps else None},
    }


def classify(s: dict, cfg: dict) -> tuple[str, list[str]]:
    h, sw = cfg["health"], cfg["sweep"]
    why = []
    c = s["client"]
    if s["n_cap_skipped"] > h["cap_skipped_max"]:
        why.append(f"{s['n_cap_skipped']} requests skipped by the concurrency cap")
    if c["dispatch_lag_p99_ms"] is not None and c["dispatch_lag_p99_ms"] > h["dispatch_lag_p99_ms"]:
        why.append(f"dispatch lag p99 {c['dispatch_lag_p99_ms']:.0f} ms")
    if c["worker_cpu_p95_cores"] is not None and c["worker_cpu_p95_cores"] > h["worker_cpu_p95_cores"]:
        why.append(f"worker CPU p95 {c['worker_cpu_p95_cores']:.2f} cores")
    if c["client_provider_gap_p50_ms"] is not None and c["client_provider_gap_p50_ms"] > h["client_provider_gap_p50_ms"]:
        why.append(f"client-provider gap {c['client_provider_gap_p50_ms']:.0f} ms")
    if why:
        return "client_invalid", why
    if s["n_429"]:
        quota = sum(v for k, v in s["n_429_by_cause"].items() if k in ("tpm", "rpm", "daily_quota"))
        return ("throttled_quota" if quota else "throttled_unknown"), [f"429 x{s['n_429']} {s['n_429_by_cause']}"]
    if s["slo_attainment"] is None or s["slo_attainment"] < sw["slo_attainment_min"]:
        why.append(f"SLO attainment {s['slo_attainment']}")
    if s["error_share"] is None or s["error_share"] > sw["error_share_max"]:
        why.append(f"error share {s['error_share']}")
    if s["achieved_ratio"] is None or s["achieved_ratio"] < sw["achieved_ratio_min"]:
        why.append(f"achieved/offered {s['achieved_ratio']}")
    return ("fail_performance", why) if why else ("pass", [])


def plan_next(history: list[dict], ladder: list[float], cfg: dict) -> dict:
    """Next sweep action from the step history [{rate, kind, status}, ...] of one workload."""
    sw = cfg["sweep"]
    done = lambda **kw: {"action": "done", **kw}  # noqa: E731
    step = lambda rate, kind: {"action": "step", "rate": round(rate, 2), "kind": kind,  # noqa: E731
                               "steady_s": sw["steady_s"] if kind == "ladder" else sw["steady_s_confirm"]}
    passed = lambda r: any(h["rate"] == r and h["status"] == "pass" for h in history)  # noqa: E731
    fails = [h for h in history if h["status"] != "pass"]
    first_fail = next((h for h in history if h["status"] != "pass" and h["kind"] == "ladder"), None)
    limit = LIMIT_OF.get(first_fail["status"]) if first_fail else "quota-safe ceiling"
    lower_bound = first_fail is None or first_fail["status"] == "client_invalid"

    if len(history) >= sw["max_steps_per_workload"]:
        cands = sorted({h["rate"] for h in history if h["status"] == "pass"})
        return done(c_ref=cands[-1] if cands else None, limit=limit, lower_bound=True, reason="step limit reached")

    n_ladder = sum(1 for h in history if h["kind"] == "ladder")
    if first_fail is None:
        if n_ladder < len(ladder):
            return step(ladder[n_ladder], "ladder")
        candidate = ladder[-1]
    else:
        r_f = first_fail["rate"]
        below = sorted({h["rate"] for h in history if h["status"] == "pass" and h["rate"] < r_f})
        if not below:
            return done(c_ref=None, limit=limit, lower_bound=False, reason=f"first step ({r_f} RPS) did not pass")
        r_p = below[-1]
        mids = [h for h in history if h["kind"] == "midpoint"]
        if not mids and first_fail["status"] != "client_invalid":
            return step((r_p + r_f) / 2, "midpoint")
        candidate = mids[0]["rate"] if mids and mids[0]["status"] == "pass" else r_p

    # confirmation: walk down until a candidate passes confirm_repeats confirmations in a row
    while candidate is not None:
        conf = [h for h in history if h["kind"] == "confirm" and h["rate"] == candidate]
        if any(h["status"] != "pass" for h in conf):
            lower = sorted({h["rate"] for h in history if h["status"] == "pass" and h["rate"] < candidate})
            candidate = lower[-1] if lower else None
            continue
        if len(conf) >= sw["confirm_repeats"]:
            failed_confirm = any(h["kind"] == "confirm" and h["status"] != "pass" for h in history)
            return done(c_ref=candidate, limit=limit, lower_bound=lower_bound,
                        reason="confirmed" + (" after a failed confirmation" if failed_confirm else ""))
        return step(candidate, "confirm")
    return done(c_ref=None, limit=limit, lower_bound=False, reason="no rate passed its confirmations")


def capacity_result(history: list[dict], ladder: list[float], cfg: dict, ceiling: dict) -> dict:
    d = plan_next(history, ladder, cfg)
    if d["action"] != "done":
        return {"complete": False}
    return {"complete": True, "c_ref_rps": d["c_ref"], "limit": d["limit"], "lower_bound": d["lower_bound"],
            "reason": d["reason"], "quota_safe_ceiling_rps": ceiling["rps"], "ceiling_binding": ceiling["binding"],
            "steps": len(history), "label": ("lower bound: no boundary reached below the quota-safe ceiling"
                                             if d["lower_bound"] and d["limit"] == "quota-safe ceiling" else
                                             "lower bound: client limit" if d["lower_bound"] else
                                             f"boundary: {d['limit']}")}
