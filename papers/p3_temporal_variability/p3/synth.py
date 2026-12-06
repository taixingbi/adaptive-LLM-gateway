"""Synthetic P3.0 campaign (validation only). Every event carries synthetic=True; figures made from it say SYNTHETIC.

Model: lognormal TTFT whose window median follows `drift(hour)` (default: none), optional rare stalls,
TPOT ~ lognormal, output ~ N(380, 15). Used to check that the analysis recovers known structure
(no variation -> homogeneity p ~ U(0,1), A/A false-regression rate of the naive test >> alpha when
variation exists, etc.).
"""

from __future__ import annotations

import math

import numpy as np

from p3.analysis import window_summary
from p3.window import tpot_ms
from p3.workload import window_schedule, window_starts


def campaign(cfg: dict, *, first_start: float = 1796572800.0, drift=lambda h: 1.0, window_sd: float = 0.0,
             stall_rate: float = 0.0, err_rate: float = 0.0, seed: int = 0) -> tuple[list[dict], dict[int, list[dict]]]:
    rng = np.random.default_rng(seed)
    rows, events = [], {}
    sched = window_schedule(cfg)
    for i, S in enumerate(window_starts(first_start, cfg)):
        hour = ((S / 3600) - 5) % 24                              # America/New_York (EST)
        wmult = drift(hour) * math.exp(rng.normal(0, window_sd))
        evs = []
        for r in sched:
            load = 1.03 if r["phase"] == "fixed" else 1.0
            ttft = 280 * wmult * load * math.exp(rng.normal(0, 0.18))
            if rng.random() < stall_rate:
                ttft += rng.uniform(2000, 12000)
            out = int(max(50, rng.normal(380, 15)))
            tp = 3.6 * wmult * math.exp(rng.normal(0, 0.08))
            e2e = ttft + tp * (out - 1)
            err = rng.random() < err_rate
            st = S + r["t"] + abs(rng.normal(0, 0.0003))
            e = {"synthetic": True, "window": i, "phase": r["phase"], "seq": r["seq"], "prompt_index": r["prompt_index"],
                 "scheduled_ts": S + r["t"], "start_ts": st, "end_ts": st + e2e / 1000, "dispatch_lag_ms": (st - S - r["t"]) * 1000,
                 "ttft_ms": None if err else ttft, "e2e_ms": 40.0 if err else e2e, "input_tokens": None if err else 1004,
                 "output_tokens": None if err else out, "stop_reason": None if err else "end_turn",
                 "error_code": "ThrottlingException" if err else None, "http_status": 429 if err else 200,
                 "success": not err, "cache_read_tokens": 0, "cache_write_tokens": 0, "in_flight_at_start": 1}
            e["tpot_ms"] = tpot_ms(e)
            evs.append(e)
        meta = {"window": i, "start_ts": S, "new_connections": 2, "dispatcher_start_late_s": 0.0}
        samples = [{"cpu_cores": 0.02, "rss_mb": 70, "fds": 12, "tcp443": 2, "net_rx_Bps": 3000.0, "in_flight": 1}]
        events[i] = evs
        rows.append({"window": i, "start_ts": S, "status": "completed", "summary": window_summary(evs, samples, meta, cfg),
                     "synthetic": True})
    return rows, events
