"""E0.1 billable steps, prepared but guarded: E1 smoke (32 requests) and
long-input calibration (5 requests + 1 unbilled validation probe).

Both refuse to run unless quota_check.require_verified_quotas(region) passes.
Every call is sequential (concurrency 1): no load is generated.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from slc.paths import RUNS_DIR
from slc.reservation import analysis as an
from slc.reservation.prompts import build_long_prompt, estimate_tokens, prompt_set

SMOKE_PER_TREATMENT = 8
LONG_CALIBRATION = [  # (label, max_tokens) — 20k-token input, ~100-token answer requested
    ("L1", 128), ("L2", 1024), ("L3", 4096), ("L4", 10000), ("L5", 10000),
]
MAX_TOKENS_VALIDATION = 10001  # expected ValidationException (above the documented 10K max output)


def smoke_plan(cfg: dict) -> list[dict]:
    prompts = prompt_set(cfg["prompt"]["n_prompts"])
    plan = []
    for name, t in cfg["treatments"].items():
        for i in range(SMOKE_PER_TREATMENT):
            plan.append({"treatment": name, "max_tokens": t["max_tokens"], "prompt_index": i,
                         "est_input_tokens": estimate_tokens(prompts[i])})
    return plan


def calibration_plan() -> list[dict]:
    plan = [{"label": lab, "max_tokens": mt, "prompt_index": k, "target_input_tokens": 20_000,
             "est_input_tokens": estimate_tokens(build_long_prompt(k))} for k, (lab, mt) in enumerate(LONG_CALIBRATION)]
    plan.append({"label": "V1-max_tokens-validation", "max_tokens": MAX_TOKENS_VALIDATION, "prompt_index": 0,
                 "target_input_tokens": 500, "est_input_tokens": estimate_tokens(prompt_set(1)[0]),
                 "expect": "ValidationException (request rejected before inference)"})
    return plan


def cost_estimate(plan: list[dict], *, output_tokens: float = 100.0, in_price: float = 0.035, out_price: float = 0.14) -> dict:
    billable = [p for p in plan if "expect" not in p]
    tin = sum(p["est_input_tokens"] for p in billable)
    tout = len(billable) * output_tokens
    return {"billable_requests": len(billable), "input_tokens": tin, "output_tokens": tout,
            "max_reserved_tokens": sum(p["est_input_tokens"] + p["max_tokens"] for p in billable),
            "cost_usd": tin / 1e6 * in_price + tout / 1e6 * out_price}


def validate_smoke(events: list[dict], cfg: dict) -> dict:
    """Output-length comparability, truncation and stop reasons by treatment."""
    by: dict[str, list[dict]] = {}
    for e in events:
        by.setdefault(e["treatment"], []).append(e)
    summ = {t: an.summarize_run(evs, warmup_s=-1, duration_s=1e12) for t, evs in by.items()}
    return {"by_treatment": {t: {k: s[k] for k in ("requests", "successful_request_rate", "mean_input_tokens", "mean_output_tokens",
                                                   "sd_output_tokens", "truncation_rate", "stop_reasons", "p50_ttft_ms")}
                             for t, s in summ.items()},
            "validity": an.validity(summ, cfg)}


def poll_cloudwatch_delay(collector, start: datetime, *, every_s: float = 30.0, max_wait_s: float = 900.0,
                          sleep=time.sleep, now=lambda: datetime.now(timezone.utc)) -> dict:  # pragma: no cover - AWS
    """Poll until the smoke minutes appear; first appearance - period end = delay."""
    from slc.reservation.cloudwatch import reporting_delays

    rows: list[dict] = []
    deadline = now() + timedelta(seconds=max_wait_s)
    while now() < deadline:
        rows += collector.fetch(start - timedelta(minutes=1), now())
        if any(r["label"] == "profile_Invocations" for r in rows) and (now() - start).total_seconds() > 240:
            break
        sleep(every_s)
    d = reporting_delays([r for r in rows if r["label"] == "profile_Invocations"])
    return {"polls_every_s": every_s, "delays_s": d, "note": "resolution = polling interval"}


def run_sequential(plan: list[dict], *, region: str, model_id: str, cfg: dict, out_dir: Path, long: bool,
                   execute: bool) -> dict:  # pragma: no cover - AWS
    from slc.reservation.client import invoke_stream, make_bedrock_client
    from slc.reservation.quota_check import require_verified_quotas
    from slc.reservation.readiness import require_ready

    est = cost_estimate(plan)
    print(json.dumps(est, indent=2))
    if not execute:
        print("NOT executed (add --execute after approval).")
        return {"status": "not_run", **est}
    require_verified_quotas(region)
    require_ready()
    client = make_bedrock_client(region, max_workers=2, connect_timeout_s=5, read_timeout_s=120)
    out_dir.mkdir(parents=True, exist_ok=True)
    if (out_dir / "requests.jsonl").exists():
        raise SystemExit(f"{out_dir} already has data; use a new campaign")
    events = []
    for k, p in enumerate(plan):
        text = build_long_prompt(p["prompt_index"]) if long and p["target_input_tokens"] > 1000 else prompt_set(16)[p["prompt_index"]]
        ev = invoke_stream(client, model_id=model_id, prompt=text, max_tokens=p["max_tokens"],
                           inference_config=cfg["target"]["inference_config"], burndown_rate=cfg["target"]["burndown_rate"],
                           meta={**p, "seq": k, "scheduled_t": 0.0, "planned_input_tokens": p["est_input_tokens"]})
        events.append(ev)
        with (out_dir / "requests.jsonl").open("a") as fh:
            fh.write(json.dumps(ev, default=str) + "\n")
        if ev.get("daily_quota_exhausted"):
            raise SystemExit("Too many tokens per day: stopped, no retry")
        if ev.get("throttled"):
            print(f"throttled ({ev.get('throttle_cause')}); stopping sequential calibration, no retry")
            break
    return {"status": "done", "events": len(events)}
