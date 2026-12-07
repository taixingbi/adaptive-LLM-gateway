"""Synthetic sweep and campaign data with KNOWN structure, for validating the analysis (never results).

Every event, session and step carries synthetic=True; figures made from it are titled SYNTHETIC and written to
experiments/plots/synthetic/ (git-ignored).

Campaign model, log TTFT of a measured request in session (W, L) starting at time t:
    mu_W + 0.03 * frac_L + beta_{W,L} * f(t) + order * probe_first + session noise + request noise
    beta_{W,L} = s_W * (1 + amp * (frac_L - 0.2) / 0.7)        amp = amplification heavy vs light
    f(t) = drift * sin(2 pi t / 24 h)                               common temporal factor
Heavy sessions get 429s with probability p429 * exp(k f(t)).
"""

from __future__ import annotations

import math

import numpy as np

from p31.analysis import session_summary
from p31.design import freeze_design
from p31.sweep import capacity_result, plan_next
from p31.workload import WORKLOADS, ladder, quota_ceiling

MU = {"W1": math.log(300), "W2": math.log(560), "W3": math.log(300), "W4": math.log(560)}


def campaign(cfg: dict, *, c_ref: dict | None = None, drift: float = 0.06, amp: float = 1.0, s_w: dict | None = None,
             order: float = 0.0, session_sd: float = 0.01, p429: float = 0.0, max_requests: int | None = 300,
             missing: int = 0, seed: int = 0, start_ts: float = 1796648400.0) -> tuple[list[dict], dict[int, list[dict]], dict]:
    rng = np.random.default_rng(seed)
    c_ref = c_ref or {w: quota_ceiling(cfg, w)["rps"] for w in WORKLOADS}
    des = freeze_design(cfg, c_ref)
    s_w = s_w or {w: 1.0 for w in WORKLOADS}
    lv_frac = cfg["campaign"]["load_levels"]
    rows, events = [], {}
    n = len(des["schedule"]) // cfg["campaign"]["blocks"]
    drop = set(rng.choice(len(des["schedule"]), size=missing, replace=False).tolist()) if missing else set()
    for s in des["schedule"]:
        i = s["index"]
        S = start_ts + des["block_starts_s"][s["block"]] + (i % n) * cfg["campaign"]["slot_s"]
        if i in drop:
            rows.append({**s, "start_ts": S, "status": "missed", "synthetic": True})
            continue
        w, lv = s["workload"], s["level"]
        frac = lv_frac[lv]
        f = drift * math.sin(2 * math.pi * (S - start_ts) / 86400)
        beta = s_w[w] * (1 + amp * (frac - 0.2) / 0.7)
        sess_mu = MU[w] + 0.03 * frac + beta * f + rng.normal(0, session_sd) + (order if s["probe_first"] else 0.0)
        probe_mu = MU[w] + s_w[w] * f + rng.normal(0, session_sd)
        rate = des["rates_rps"][s["condition"]]
        nm = int(round(rate * des["measure_s"]))
        if max_requests:
            nm = min(nm, max_requests)
        ev = []
        p = cfg["workloads"][w]
        off = cfg["campaign"]["offsets"]["probe_first" if s["probe_first"] else "probe_last"]
        for ph, mu, cnt, r in (("measure", sess_mu, nm, rate), ("probe", probe_mu, 60, 0.5)):
            for k in range(cnt):
                t_rel = off[ph] + k * (des["measure_s"] + cfg["campaign"]["ramp_s"]) / max(cnt, 1) if ph == "measure" else off[ph] + k / r
                t0 = S + t_rel
                thr = ph == "measure" and lv == "heavy" and rng.random() < p429 * math.exp(20 * f)
                ttft = float(np.exp(mu + rng.normal(0, 0.25)))
                out = int(p["output_target"] * rng.uniform(0.95, 1.05))
                tpot = float(2.5 * math.exp(0.5 * f + rng.normal(0, 0.1)))
                e = {"phase": ph, "seq": k, "workload": w, "synthetic": True, "start_ts": t0, "scheduled_ts": t0, "t": t_rel,
                     "dispatch_lag_ms": 0.1, "in_flight_at_start": 1, "cap_skipped": False, "input_tokens": p["input_target"]}
                if thr:
                    e.update({"success": False, "http_status": 429, "throttle_cause": "tpm", "error_code": "ThrottlingException"})
                else:
                    e2e = ttft + (out - 1) * tpot
                    e.update({"success": True, "http_status": 200, "ttft_ms": ttft, "tpot_ms": tpot, "e2e_ms": e2e,
                              "output_tokens": out, "provider_latency_ms": e2e - 4.0})
                ev.append(e)
        summ = session_summary(ev, [], cfg, s, {**des, "measure_s": nm / rate if max_requests else des["measure_s"]})
        rows.append({**s, "start_ts": S, "status": "completed", "summary": summ, "synthetic": True})
        events[i] = ev
    return rows, events, des


def sweep(cfg: dict, *, boundary: dict | None = None, throttle_at: dict | None = None, seed: int = 0) -> tuple[list[dict], dict]:
    """Synthetic sweep histories driven by the real decision logic. boundary[W]: performance boundary (RPS);
    throttle_at[W]: rate from which 429s appear. Workloads with neither climb to the quota-safe ceiling."""
    rng = np.random.default_rng(seed)
    boundary, throttle_at = boundary or {}, throttle_at or {}
    steps, caps = [], {}
    for w in WORKLOADS:
        ceil = quota_ceiling(cfg, w)
        lad = ladder(cfg, w, ceil["rps"])
        hist = []
        while True:
            d = plan_next(hist, lad, cfg)
            if d["action"] == "done":
                break
            r = d["rate"]
            b = boundary.get(w, 1e9)
            att = 0.999 if r < 0.8 * b else max(0.5, 0.999 - 0.6 * (r - 0.8 * b) / b) + rng.normal(0, 0.005)
            n429 = int(r * d["steady_s"] * 0.03) if r >= throttle_at.get(w, 1e9) else 0
            status = "throttled_quota" if n429 else ("pass" if att >= cfg["sweep"]["slo_attainment_min"] else "fail_performance")
            p50 = math.exp(MU[w]) * (1 + 0.4 * max(0.0, r / b - 0.6) if b < 1e9 else 1 + 0.002 * r)
            h = {"workload": w, "step": len(hist), "rate": r, "kind": d["kind"], "steady_s": d["steady_s"], "status": status,
                 "synthetic": True, "summary": {"rate": r, "slo_attainment": att, "goodput_rps": att * r, "n_429": n429,
                                                "n_sent": int(r * d["steady_s"]), "n_503": 0,
                                                "ttft_ms": {"p50": p50, "p95": p50 * 1.6}, "tpot_ms": {"p50": 2.5, "p95": 3.2},
                                                "e2e_ms": {"p50": p50 + 2.5 * cfg["workloads"][w]["output_target"], "p95": None},
                                                "concurrency_mean": r * (p50 + 2.5 * cfg["workloads"][w]["output_target"]) / 1000}}
            hist.append(h)
            steps.append(h)
        caps[w] = capacity_result(hist, lad, cfg, ceil)
    return steps, caps
