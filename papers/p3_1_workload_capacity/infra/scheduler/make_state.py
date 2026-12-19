"""Build the launch gate's inputs from the frozen P3.1 run directory (read-only on the run data).

    PYTHONPATH=.:../p3_temporal_variability python3 infra/scheduler/make_state.py

Writes infra/scheduler/state/{approval.json, launch_plan.json} and prints their SHA-256. The deploy script uploads them
with ledger.json, sessions.jsonl and reschedule.json (copied byte-for-byte from experiments/runs/p3_1/) to s3://BUCKET/.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from p31.design import session_rows
from p31.runner import _frozen_workloads, effective_cfg, run_dir, unit_worst
from p31.workload import load_config

NY = ZoneInfo("America/New_York")
OUT = Path(__file__).parent / "state"


def ny(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=NY).timestamp()


def main() -> None:
    cfg = load_config()
    d = run_dir()
    des = json.loads((d / "frozen_design.json").read_text())
    ecfg = effective_cfg(cfg, _frozen_workloads())
    rraw = (d / "reschedule.json").read_bytes()
    resched = json.loads(rraw)["start_ts"]
    worst = {"requests": 0, "tokens": 0.0, "usd": 0.0, "tokens_by_utc_day": {}}
    for i, S in resched.items():
        s = des["schedule"][int(i)]
        w = unit_worst(ecfg, session_rows(ecfg, s, des["rates_rps"][s["condition"]], des["measure_s"]))
        day = datetime.fromtimestamp(S, timezone.utc).date().isoformat()
        worst["tokens_by_utc_day"][day] = worst["tokens_by_utc_day"].get(day, 0.0) + w["tokens"]
        for k in ("requests", "tokens", "usd"):
            worst[k] += w[k]
    plan = {
        "study": cfg["study"], "design_hash": des["design_hash"], "n_sessions_total": len(des["schedule"]),
        "remaining_worst": worst, "ec2": cfg["ec2"], "caps": cfg["caps"],
        "quota": {"cross_model_tokens_per_day": cfg["applied_quotas"]["cross_model_tokens_per_day"],
                  "headroom_tokens": cfg["safety"]["cross_model_headroom_tokens"]},
        "a4_ec2_counted_h": 48,                  # A4(a): ledger counts 48 h of EC2 before the restart
        "infra_reserve_usd": 0.50,               # S3, Lambda, Scheduler, logs, custom metrics (expected < $0.10)
        "run_end_ts": ny("2026-12-22 01:30"),    # dead-man; last session s59 starts Mon 23:40 ET
        "run_end_local": "Tue 2026-12-22 01:30 America/New_York",
    }
    appr = {
        "approved": cfg["approval"]["approved"], "approved_by": cfg["approval"]["approved_by"],
        "approved_utc": cfg["approval"]["approved_utc"], "scope": cfg["approval"]["scope"],
        "budget_usd": cfg["approval"]["approved_budget_usd"],
        "amendment_A4": {"approved": True, "approved_by": json.loads(rraw)["approved_by"],
                         "text": "docs/PREREGISTRATION.md row 2026-12-18 22:51"},
        "reschedule_sha256": hashlib.sha256(rraw).hexdigest(), "design_hash": des["design_hash"],
        "launch_window_ts": {"from": ny("2026-12-21 02:55"), "until": ny("2026-12-21 03:45")},
        "launch_window_local": "Mon 2026-12-21 02:55-03:45 America/New_York (s60 probe starts 03:57)",
        "created_utc": datetime.now(timezone.utc).isoformat(),
    }
    OUT.mkdir(exist_ok=True)
    for name, obj in (("approval.json", appr), ("launch_plan.json", plan)):
        b = json.dumps(obj, indent=1, sort_keys=True).encode()
        (OUT / name).write_bytes(b)
        print(name, hashlib.sha256(b).hexdigest())
    print(json.dumps({"remaining_worst": {**worst, "tokens_by_utc_day": {k: round(v / 1e6, 2) for k, v in worst["tokens_by_utc_day"].items()}}}))


if __name__ == "__main__":
    main()
