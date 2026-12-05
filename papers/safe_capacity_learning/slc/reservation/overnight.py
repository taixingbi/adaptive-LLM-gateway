"""Overnight autonomous stages (authorized 2026-12-05). Guarded by the ledger.

Stages write raw events incrementally to experiments/runs/reservation/aws/overnight/<exp_id>/
and are skipped on resume once marked done. Nothing here runs as root: the
Bedrock client is built from the configured invoke profile (temporary STS credentials).
"""

from __future__ import annotations

import json
import resource
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from slc.reservation import analysis as an
from slc.reservation.calibration import LONG_CALIBRATION, MAX_TOKENS_VALIDATION
from slc.reservation.client import invoke_stream, make_bedrock_client
from slc.reservation.ledger import ROOT, Ledger, config, manifest_entry
from slc.reservation.prompts import build_long_prompt, estimate_tokens, prompt_set
from slc.reservation.runner import load_config

INFER = {"temperature": 0.0, "topP": 1.0}


class StopAWS(SystemExit):
    """Hard blocker: access denied or daily quota. AWS work stops; offline continues."""


def _raise_fd_limit(n: int) -> int:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(max(soft, n), hard)
    if target > soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


def client(max_workers: int = 16):
    cfg = config()
    return make_bedrock_client(cfg["source_region"], max_workers=max_workers, connect_timeout_s=10, read_timeout_s=120,
                               profile=cfg["identities"]["invoke"])


def _exp_dir(exp_id: str) -> Path:
    d = ROOT / exp_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _append(path: Path, ev: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, default=str) + "\n")


def _check_hard_stop(ev: dict) -> None:
    if ev.get("daily_quota_exhausted"):
        raise StopAWS("Too many tokens per day: AWS work stopped, no retry")
    if ev.get("error_code") in ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException"):
        raise StopAWS(f"credentials blocked: {ev.get('error_code')}: {ev.get('error_message')}")


def _guard(ledger: Ledger, exp_id: str, *, requests: float, tokens: float, cost: float, minutes: float) -> bool:
    if ledger.completed(exp_id):
        print(f"[skip] {exp_id} already done")
        return False
    ok, why = ledger.check(requests=requests, tokens=tokens, cost_usd=cost, minutes=minutes)
    if not ok:
        ledger.mark(exp_id, "skipped-budget", reason=why)
        raise SystemExit(f"[budget] {exp_id}: {why}")
    return True


def _cost(tin: float, tout: float) -> float:
    p = config()["pricing_usd_per_million"]
    return tin / 1e6 * p["input"] + tout / 1e6 * p["output"]


# ---------------------------------------------------------------------------
# S1 smoke: 32 sequential requests, four max_tokens treatments
# ---------------------------------------------------------------------------
def s1_smoke(ledger: Ledger) -> dict:
    exp = "S1_smoke"
    cfg = load_config()
    prompts = prompt_set(16)
    plan = [(t, v["max_tokens"], i) for t, v in cfg["treatments"].items() for i in range(8)]
    if not _guard(ledger, exp, requests=32, tokens=32 * 700, cost=_cost(32 * 600, 32 * 128), minutes=5):
        return {}
    d, started, events = _exp_dir(exp), datetime.now(timezone.utc), []
    c = client(4)
    ledger.mark(exp, "running")
    order = sorted(plan, key=lambda x: (x[2], x[0]))  # interleave treatments over time
    for k, (t, mt, i) in enumerate(order):
        ev = invoke_stream(c, model_id=config()["model_id"], prompt=prompts[i], max_tokens=mt, inference_config=INFER,
                           burndown_rate=1.0, meta={"treatment": t, "seq": k, "prompt_index": i, "scheduled_t": 0.0,
                                                    "planned_input_tokens": estimate_tokens(prompts[i])})
        _append(d / "requests.jsonl", ev)
        events.append(ev)
        ledger.record_events(exp, [ev])
        _check_hard_stop(ev)
    from slc.reservation.calibration import validate_smoke

    val = validate_smoke(events, cfg)
    usage = ledger.state["experiments"][exp]["usage"]
    manifest_entry(exp, config_obj={"plan": "8 x {128,512,1024,4096}", "prompts": "bounded_list_v1 x8", "inference": INFER},
                   seeds={"prompt_indices": list(range(8))}, started=started, ended=datetime.now(timezone.utc),
                   usage=usage, validation=val, raw_paths=[str(d / "requests.jsonl")])
    (d / "summary.json").write_text(json.dumps(val, indent=2, default=str))
    ledger.mark(exp, "done", validation_ok=val["validity"]["valid"])
    return val


# ---------------------------------------------------------------------------
# S2 long-input calibration: 5 x ~20k input + 1 max_tokens validation probe
# ---------------------------------------------------------------------------
def s2_calibration(ledger: Ledger) -> dict:
    exp = "S2_long_calibration"
    if not _guard(ledger, exp, requests=6, tokens=6 * 21000, cost=_cost(6 * 21000, 6 * 128), minutes=5):
        return {}
    d, started, events = _exp_dir(exp), datetime.now(timezone.utc), []
    c = client(4)
    ledger.mark(exp, "running")
    plan = [(lab, mt, k, build_long_prompt(k)) for k, (lab, mt) in enumerate(LONG_CALIBRATION)]
    plan.append(("V1-max_tokens-validation", MAX_TOKENS_VALIDATION, 0, prompt_set(1)[0]))
    for k, (lab, mt, i, text) in enumerate(plan):
        ev = invoke_stream(c, model_id=config()["model_id"], prompt=text, max_tokens=mt, inference_config=INFER, burndown_rate=1.0,
                           meta={"label": lab, "seq": k, "prompt_index": i, "scheduled_t": 0.0, "planned_input_tokens": estimate_tokens(text)})
        _append(d / "requests.jsonl", ev)
        events.append(ev)
        ledger.record_events(exp, [ev])
        _check_hard_stop(ev)
    rows = [{k: e.get(k) for k in ("label", "max_tokens", "planned_input_tokens", "input_tokens", "output_tokens", "stop_reason",
                                   "ttft_ms", "e2e_ms", "provider_latency_ms", "error_code", "error_message", "success")} for e in events]
    val = {"rows": rows,
           "max_tokens_10000_accepted": all(r["success"] for r in rows if r["max_tokens"] == 10000),
           "max_tokens_10001_rejected": any(r["max_tokens"] == MAX_TOKENS_VALIDATION and r["error_code"] == "ValidationException" for r in rows)}
    manifest_entry(exp, config_obj={"plan": "5 x ~20k input (128,1024,4096,10000,10000) + 10001 validation"},
                   seeds={}, started=started, ended=datetime.now(timezone.utc), usage=ledger.state["experiments"][exp]["usage"],
                   validation=val, raw_paths=[str(d / "requests.jsonl")])
    (d / "summary.json").write_text(json.dumps(val, indent=2, default=str))
    ledger.mark(exp, "done")
    return val


# ---------------------------------------------------------------------------
# Concurrent burst primitive (used by S3 capability test and E1-L trials)
# ---------------------------------------------------------------------------
def burst(c, *, n: int, prompt: str, max_tokens: int, role: str, meta: dict, out: Path, t_origin: float,
          start_event: threading.Event | None = None) -> tuple[list[threading.Thread], list[dict]]:
    """Start n threads that fire together when start_event is set (or immediately)."""
    results: list[dict] = []
    lock = threading.Lock()
    go = start_event or threading.Event()

    def work(k: int) -> None:
        go.wait()
        ev = invoke_stream(c, model_id=config()["model_id"], prompt=prompt, max_tokens=max_tokens, inference_config=INFER,
                           burndown_rate=1.0, meta={**meta, "role": role, "seq": k, "scheduled_t": 0.0,
                                                    "planned_input_tokens": estimate_tokens(prompt)})
        ev["t"] = ev["start_ts"] - t_origin
        with lock:
            results.append(ev)
            _append(out, ev)

    threads = [threading.Thread(target=work, args=(k,), daemon=True) for k in range(n)]
    for th in threads:
        th.start()
    if start_event is None:
        go.set()
    return threads, results


def burst_stats(events: list[dict]) -> dict:
    if not events:
        return {}
    starts = sorted(e["start_ts"] for e in events)
    ends = sorted(e["end_ts"] for e in events)
    durs = sorted(e["e2e_ms"] / 1000 for e in events if e.get("success"))
    thr = [e for e in events if e.get("throttled")]
    causes: dict[str, int] = {}
    for e in thr:
        causes[e.get("throttle_cause") or "unknown"] = causes.get(e.get("throttle_cause") or "unknown", 0) + 1
    other = [e for e in events if e.get("error_code") and not e.get("throttled")]
    return {
        "n": len(events), "dispatch_spread_s": starts[-1] - starts[0],
        "dispatch_p50_s": starts[len(starts) // 2] - starts[0], "dispatch_p95_s": starts[int(0.95 * (len(starts) - 1))] - starts[0],
        "last_end_s": ends[-1] - starts[0],
        "duration_p50_s": durs[len(durs) // 2] if durs else None, "duration_p95_s": durs[int(0.95 * (len(durs) - 1))] if durs else None,
        "throttle_rate": len(thr) / len(events), "throttle_causes": causes,
        "other_errors": {e.get("error_code"): sum(1 for x in other if x.get("error_code") == e.get("error_code")) for e in other},
        "mean_output_tokens": (sum(e["output_tokens"] for e in events if e.get("success")) / max(1, sum(1 for e in events if e.get("success")))),
        "mean_input_tokens": (sum(e["input_tokens"] for e in events if e.get("success")) / max(1, sum(1 for e in events if e.get("success")))),
    }


# ---------------------------------------------------------------------------
# S3 dispatch capability: concurrent bursts, small reservations (far below TPM)
# ---------------------------------------------------------------------------
def s3_dispatch(ledger: Ledger, sizes=(50, 200, 500, 1000), cooldown_s: float = 75.0) -> dict:
    exp = "S3_dispatch_capability"
    tok = sum(sizes) * 650
    if not _guard(ledger, exp, requests=sum(sizes), tokens=tok, cost=_cost(sum(sizes) * 520, sum(sizes) * 128),
                  minutes=len(sizes) * (cooldown_s + 30) / 60):
        return {}
    _raise_fd_limit(max(sizes) * 2 + 256)
    d, started = _exp_dir(exp), datetime.now(timezone.utc)
    c = client(max(sizes) + 16)
    prompt = prompt_set(1)[0]
    ledger.mark(exp, "running")
    out = {}
    for n in sizes:
        t0 = time.time()
        threads, res = burst(c, n=n, prompt=prompt, max_tokens=128, role="capability", meta={"burst_n": n},
                             out=d / "requests.jsonl", t_origin=t0)
        for th in threads:
            th.join(timeout=300)
        ledger.record_events(exp, res)
        for ev in res:
            _check_hard_stop(ev)
        out[n] = burst_stats(res)
        print(f"[S3] burst {n}: {json.dumps(out[n])}", flush=True)
        (d / "summary.json").write_text(json.dumps(out, indent=2, default=str))
        time.sleep(cooldown_s)
    manifest_entry(exp, config_obj={"sizes": list(sizes), "max_tokens": 128, "cooldown_s": cooldown_s}, seeds={},
                   started=started, ended=datetime.now(timezone.utc), usage=ledger.state["experiments"][exp]["usage"],
                   validation=out, raw_paths=[str(d / "requests.jsonl")])
    ledger.mark(exp, "done")
    return out


# ---------------------------------------------------------------------------
# Full chain: S1 -> S2 -> S3 -> re-solve -> E1-L pilot -> gate -> formal -> E1 control
# ---------------------------------------------------------------------------
FORMAL_DELAYS = ["during", 0.0, 1.0, 5.0, 15.0, 30.0, 60.0]


def measured_design(s3: dict) -> tuple:
    """Re-solve E1-L from verified quotas + S3 measurements (duration, dispatch spread)."""
    from slc.reservation.probe import ProbeDesign, pairwise_discriminability, sweep_pattern

    cfg = config()
    q = cfg["verified_quotas"]
    ok_sizes = {int(n): v for n, v in s3.items() if v.get("duration_p50_s") and v["dispatch_spread_s"] <= 0.25 * v["duration_p50_s"]}
    if not ok_sizes:
        return None, {"reason": "no burst size met dispatch spread <= 0.25 x duration"}
    n_max = max(ok_sizes)
    dur = ok_sizes[n_max]["duration_p50_s"]
    spread = ok_sizes[n_max]["dispatch_spread_s"]
    best = None
    for n1 in range(100, n_max + 1, 50):
        for n2 in range(50, n_max - n1 + 1, 50):
            d = ProbeDesign(q_tpm=q["tpm"], q_rpm=q["rpm"], input_tokens=520, n_conditioner=n1, n_probe=n2)
            c = d.checks()
            if not all(c.values()):
                continue
            pat = sweep_pattern(d, seeds=1, latency_s=dur, dispatch_spread_s=spread)
            sep = min(v["max_gap"] for v in pairwise_discriminability(pat).values())
            tok = d.per_trial(d.m_hi)["consumed"]
            if best is None or (round(sep, 2), -tok) > best[0]:
                best = ((round(sep, 2), -tok), d, pat)
    if best is None:
        return None, {"reason": f"no feasible design with n_total <= {n_max} (laptop dispatch capability)",
                      "n_max": n_max, "duration_s": dur, "spread_s": spread}
    return best[1], {"n_max": n_max, "duration_s": dur, "spread_s": spread, "separation": best[0][0], "pattern": best[2]}


def run_all() -> dict:  # pragma: no cover - AWS
    """Resumable; every stage checks the ledger and stops on hard blockers."""
    from slc.reservation import e1l
    from slc.reservation.probe import pairwise_discriminability

    L = Ledger()
    status = {}
    try:
        status["S1"] = s1_smoke(L) or "skipped"
        status["S2"] = s2_calibration(L) or "skipped"
        s3 = s3_dispatch(L) or json.loads((ROOT / "S3_dispatch_capability" / "summary.json").read_text())
        design, info = measured_design(s3)
        (ROOT / "e1l_design.json").write_text(json.dumps({"design": design.to_dict() if design else None, "info": info}, indent=2, default=str))
        if design is None:
            L.mark("E1L_pilot", "blocked-design", **info)
            return status
        n_max = info["n_max"]
        rungs = e1l.ladder_designs(design, n_max=n_max)
        c = client(n_max + 16)
        _raise_fd_limit(2 * n_max + 256)
        prompt = prompt_set(1)[0]
        ladder_results = {}
        L.mark("E1L_ladder", "running")
        for k, dk in rungs:
            if dk is None:
                continue
            tr = e1l.plan_trials(["during"], 2, seed=20261205, prefix=f"ladder{k}")
            ladder_results[k] = e1l.run_campaign(c, dk, tr, out_dir=ROOT / "E1L_ladder" / f"x{k}", model_id=config()["model_id"],
                                                 conditioner_prompt=prompt, probe_prompt=prompt, ledger=L, exp_id="E1L_ladder")
        onset = e1l.ladder_onset(ladder_results)
        (ROOT / "E1L_ladder" / "analysis.json").write_text(json.dumps(onset, indent=2, default=str))
        L.mark("E1L_ladder", "done", onset=onset["onset_multiple"])
        reachable = [(k, dk) for k, dk in rungs if dk is not None]
        if not reachable:
            L.mark("E1L_formal", "blocked-design", reason="no ladder rung within dispatch capability")
            return status
        chosen = next((dk for k, dk in reachable if onset["onset_multiple"] is not None and k >= onset["onset_multiple"]), reachable[-1][1])
        formal = e1l.plan_trials(FORMAL_DELAYS, 5, seed=20261205, prefix="formal")
        L.mark("E1L_formal", "running", design=chosen.to_dict())
        res = e1l.run_campaign(c, chosen, formal, out_dir=ROOT / "E1L_formal", model_id=config()["model_id"],
                               conditioner_prompt=prompt, probe_prompt=prompt, ledger=L, exp_id="E1L_formal")
        eff = e1l.cell_effects(res)
        v = e1l.verdict(eff, e1l.regime_ok(res, chosen))
        (ROOT / "E1L_formal" / "analysis.json").write_text(json.dumps({"effects": eff, "verdict": v}, indent=2, default=str))
        L.mark("E1L_formal", "done", verdict=v["verdict"])
    except StopAWS as exc:
        L.state["blocker"] = {"utc": datetime.now(timezone.utc).isoformat(), "detail": str(exc)}
        L.save()
        status["blocker"] = str(exc)
    return status
