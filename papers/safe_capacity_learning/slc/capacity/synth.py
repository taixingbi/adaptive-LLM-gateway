"""SYNTHETIC event generators for testing the capacity-phase analyses and figures. NOT measurements.

Every event carries synthetic: True. Nothing here is written under
experiments/runs or experiments/summaries by default.
"""

from __future__ import annotations

import random

from slc.capacity import designs

MSG = "Service capacity limit has been reached. Please try again later."


def _event(rng: random.Random, *, t0: float, role: str, max_tokens: int, p503: float, ttft_ms: float = 600.0, **meta) -> dict:
    start = t0 + rng.random() * 0.2
    if rng.random() < p503:
        return {"synthetic": True, "role": role, "max_tokens": max_tokens, "start_ts": start, "end_ts": start + 3.5,
                "e2e_ms": 3500.0, "ttft_ms": None, "error_code": "ServiceUnavailableException", "http_status": 503,
                "error_message": MSG, "success": False, "input_tokens": None, "output_tokens": None,
                "nominal_reservation": 384 + max_tokens, "stop_reason": None, **meta}
    ttft = ttft_ms * (0.8 + 0.4 * rng.random())
    return {"synthetic": True, "role": role, "max_tokens": max_tokens, "start_ts": start, "end_ts": start + ttft / 1000 + 0.3,
            "e2e_ms": ttft + 300.0, "ttft_ms": ttft, "error_code": None, "http_status": 200, "error_message": None,
            "success": True, "input_tokens": 384, "output_tokens": 100, "nominal_reservation": 384 + max_tokens,
            "stop_reason": "end_turn", **meta}


def e1r(*, n_blocks: int = 30, n_treatment: int = 60, n_sentinel: int = 5, p_any: dict | None = None,
        share_if_any: float = 0.03, seed: int = 0) -> tuple[list[dict], list[dict]]:
    """Per arm, a trial has a 503 episode with probability p_any[arm]; inside an episode each
    treatment request gets a 503 with probability share_if_any."""
    p_any = p_any or {"R1": 0.0, "R2": 0.1, "R3": 0.33}
    rng = random.Random(f"synth-e1r:{seed}")
    cfg = designs.load("capacity_e1r.yaml")
    trials, events = [], []
    sched = [r for r in designs.e1r_schedule(cfg) if r["block"] <= n_blocks]
    for i, r in enumerate(sched):
        t0 = 1_000_000.0 + 150 * i
        p = share_if_any if rng.random() < p_any[r["arm"]] else 0.0
        trials.append({"trial_id": r["trial_id"], "block": r["block"], "arm": r["arm"], "session": r["session"],
                       "fire_at": t0, "warmups_running_at_fire": 0, "synthetic": True})
        for k in range(n_treatment):
            events.append(_event(rng, t0=t0, role="treatment", max_tokens=r["max_tokens"], p503=p, trial_id=r["trial_id"],
                                 arm=r["arm"], block=r["block"], seq=k, proc=k % 8))
        for k in range(n_sentinel):
            events.append(_event(rng, t0=t0 + 0.3, role="sentinel", max_tokens=128, p503=0.0, trial_id=r["trial_id"],
                                 arm=r["arm"], block=r["block"], seq=k, proc=k % 8))
    return trials, events


def e2(*, blocks: int = 3, a_rate: float = 2.0, b_n: int = 40, p_b: dict | None = None, a_ttft_shift: dict | None = None,
       seed: int = 0) -> tuple[list[dict], list[dict], list[dict]]:
    p_b = p_b or {"B0": 0.0, "B1": 0.0, "B2": 0.0, "B3": 0.05}
    a_ttft_shift = a_ttft_shift or {}
    rng = random.Random(f"synth-e2:{seed}")
    cfg = designs.load("capacity_e2_pilot.yaml")
    cfg = {**cfg, "blocks": blocks}
    windows, a_ev, b_ev = [], [], []
    for i, w in enumerate(designs.e2_schedule(cfg)):
        fire = 2_000_000.0 + 200 * i
        windows.append({**w, "fire_at": fire, "synthetic": True})
        for k in range(int(a_rate * 90)):
            t = fire - 30 + k / a_rate
            shift = a_ttft_shift.get(w["condition"], 0.0) if 0 <= t - fire < 30 else 0.0
            a_ev.append(_event(rng, t0=t, role="foreground", max_tokens=128, p503=0.0, ttft_ms=500 + shift,
                               window_id=w["window_id"]))
        for k in range(w["b_n"]):
            b_ev.append(_event(rng, t0=fire, role="background", max_tokens=w["b_max_tokens"], p503=p_b[w["condition"]],
                               window_id=w["window_id"]))
    return windows, a_ev, b_ev


def e1d_rows(*, model: str = "nominal_total", reps: int = 4, seed: int = 0, n_scale: float = 1.0) -> list[dict]:
    """Trial-level counts under a chosen generating explanation."""
    import math

    rng = random.Random(f"synth-e1d:{seed}:{model}")
    rows = []
    for r in designs.e1d_schedule():
        if r["rep"] > reps:
            continue
        m, n, nom = r["max_tokens"], r["n"], r["nominal"]
        z = {"nominal_total": -12 + 0.7 * math.log(nom), "max_tokens": -9 + 0.6 * math.log(m),
             "concurrency": -10 + 0.8 * math.log(n), "intercept": -6.0}[model]
        p = 1 / (1 + math.exp(-z))
        nn = max(1, int(n * n_scale))
        k = sum(rng.random() < p for _ in range(nn))
        rows.append({"rep": r["rep"], "n": n, "max_tokens": m, "nominal": nom, "n_capacity_503": k, "n_offered": nn,
                     "synthetic": True})
    return rows


def e1s_events(*, duration_s: float = 60, rate: float = 10, p_during: float = 0.02, p_after: float = 0.0,
               after_s: float = 60, seed: int = 0) -> list[dict]:
    rng = random.Random(f"synth-e1s:{seed}")
    out = []
    t0 = 3_000_000.0
    for k in range(int(rate * (duration_s + after_s))):
        t = t0 + k / rate
        p = p_during if t - t0 < duration_s else p_after
        out.append(_event(rng, t0=t, role="pressure" if t - t0 < duration_s else "sentinel", max_tokens=10000, p503=p))
    return out
