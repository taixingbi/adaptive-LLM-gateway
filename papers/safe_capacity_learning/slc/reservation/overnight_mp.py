"""Window-2 stages using the multi-process dispatcher (2026-12-05 deviation, before any E1-L data).

S3 showed the single-process dispatcher cannot put more than 50 requests in
flight within the pre-declared rule (dispatch spread <= 0.25 x duration), so
the original chain stopped at `E1L_pilot: blocked-design`. Here:

  S3b  dispatch capability with mpdispatch (same rule, same small reservations)
  re-solve the design from S3b (same measured_design rule)
  E1L_ladder_mp  1.2 / 2 / 3 x TPM rungs, "during" probe, 2 reps (same as before)
  E1L_formal_mp  7 delays x 2 arms x 5 reps at the onset rung (same verdict rules)

Only the dispatcher changes; designs, thresholds, seeds and verdict rules do not.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

from slc.reservation import e1l
from slc.reservation import mpdispatch as mpd
from slc.reservation.ledger import ROOT, Ledger, config, manifest_entry
from slc.reservation.overnight import (FORMAL_DELAYS, INFER, StopAWS, _check_hard_stop, _cost, _guard, burst_stats,
                                       measured_design)
from slc.reservation.prompts import estimate_tokens, prompt_set


def _next_fire(lead_s: float = 25.0) -> float:
    """Fire 1 s after the next minute boundary that leaves `lead_s` for warm-up."""
    now = time.time()
    t = math.floor(now / 60) * 60 + 61
    while t - now < lead_s + 5:
        t += 60
    return float(t)


def _append(path: Path, evs: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for e in evs:
            fh.write(json.dumps(e, default=str) + "\n")


def _dispatch(jobs, *, delay="during", fire_at=None) -> dict:  # pragma: no cover - AWS
    cfg = config()
    n = len(jobs)
    return mpd.dispatch(jobs, region=cfg["source_region"], profile=cfg["identities"]["invoke"], model_id=cfg["model_id"],
                        infer=INFER, n_procs=min(8, max(1, math.ceil(n / 125))), fire_at=fire_at or _next_fire(), delay=delay)


def s3b_dispatch(L: Ledger, sizes=(1000, 1700, 2500), cooldown_s: float = 75.0) -> dict:  # pragma: no cover - AWS
    exp = "S3b_dispatch_capability_mp"
    d = ROOT / exp
    if L.completed(exp):
        return json.loads((d / "summary.json").read_text())
    if not _guard(L, exp, requests=2 * sum(sizes), tokens=sum(sizes) * 650, cost=_cost(sum(sizes) * 520, sum(sizes) * 128),
                  minutes=len(sizes) * (cooldown_s + 90) / 60):
        return {}
    started = datetime.now(timezone.utc)
    prompt = prompt_set(1)[0]
    L.mark(exp, "running")
    out = {}
    for n in sizes:
        jobs = [mpd.Job("capability", k, 128, prompt, {"burst_n": n, "planned_input_tokens": estimate_tokens(prompt)})
                for k in range(n)]
        r = _dispatch(jobs)
        for e in r["events"]:
            e["t"] = e["start_ts"] - r["fire_at"]
        _append(d / "requests.jsonl", r["events"])
        _append(d / "warmup.jsonl", r["warmup"])
        L.record_events(exp, r["events"] + r["warmup"])
        for e in r["events"] + r["warmup"]:
            _check_hard_stop(e)
        out[n] = burst_stats(r["events"])
        out[n]["warmup_errors"] = sorted({w.get("error_code") for w in r["warmup"]} - {None})
        out[n]["warmup_input_tokens"] = sum(int(w.get("input_tokens") or 0) for w in r["warmup"])
        print(f"[S3b] burst {n}: {json.dumps(out[n])}", flush=True)
        (d / "summary.json").write_text(json.dumps(out, indent=2, default=str))
        time.sleep(cooldown_s)
    manifest_entry(exp, config_obj={"sizes": list(sizes), "max_tokens": 128, "dispatcher": "mpdispatch", "warm": True},
                   seeds={}, started=started, ended=datetime.now(timezone.utc), usage=L.state["experiments"][exp]["usage"],
                   validation=out, raw_paths=[str(d / "requests.jsonl"), str(d / "warmup.jsonl")])
    L.mark(exp, "done")
    return out


def make_trial_fn(L: Ledger, exp_id: str, warm_path: Path):
    """e1l.run_campaign-compatible trial runner backed by mpdispatch."""

    def trial(_client, design, spec, *, model_id, conditioner_prompt, probe_prompt, out_path, align_to_minute=True,
              sleep=time.sleep, **_):  # pragma: no cover - AWS
        m = design.m_hi if spec.arm == "M_hi" else design.m_lo
        meta = {"trial_id": spec.trial_id, "arm": spec.arm, "delay": str(spec.delay), "rep": spec.rep,
                "planned_input_tokens": design.input_tokens}
        jobs = [mpd.Job("conditioner", k, m, conditioner_prompt, meta) for k in range(design.n_conditioner)]
        jobs += [mpd.Job("probe", k, design.probe_max_tokens, probe_prompt, meta) for k in range(design.n_probe)]
        r = _dispatch(jobs, delay=spec.delay)
        for e in r["events"]:
            e["t"] = e["start_ts"] - r["fire_at"]
        _append(out_path, r["events"])
        _append(warm_path, r["warmup"])
        L.record_events(exp_id + "_warmup", r["warmup"])
        for e in r["events"] + r["warmup"]:
            _check_hard_stop(e)
        res = e1l.trial_metrics(r["events"], design, spec, r["probe_release"] - r["fire_at"])
        res["warmup_requests"] = len(r["warmup"])
        res["warmup_error_codes"] = sorted({w.get("error_code") for w in r["warmup"]} - {None})
        return res

    return trial


def run_all() -> dict:  # pragma: no cover - AWS
    L = Ledger()
    status = {}
    prompt = prompt_set(1)[0]
    mid = config()["model_id"]
    try:
        s3b = s3b_dispatch(L)
        status["S3b"] = s3b
        design, info = measured_design(s3b)
        (ROOT / "e1l_design_mp.json").write_text(json.dumps({"design": design.to_dict() if design else None, "info": info},
                                                            indent=2, default=str))
        if design is None:
            L.mark("E1L_pilot_mp", "blocked-design", **info)
            return status
        rungs = e1l.ladder_designs(design, n_max=info["n_max"])
        exp = "E1L_ladder_mp"
        ladder = {}
        L.mark(exp, "running", rungs={k: (dk.to_dict() if dk else None) for k, dk in rungs})
        for k, dk in rungs:
            if dk is None:
                continue
            tr = e1l.plan_trials(["during"], 2, seed=20261205, prefix=f"ladder{k}")
            ladder[k] = e1l.run_campaign(None, dk, tr, out_dir=ROOT / exp / f"x{k}", model_id=mid, conditioner_prompt=prompt,
                                         probe_prompt=prompt, ledger=L, exp_id=exp,
                                         trial_fn=make_trial_fn(L, exp, ROOT / exp / f"x{k}" / "warmup.jsonl"))
        onset = e1l.ladder_onset(ladder)
        (ROOT / exp / "analysis.json").write_text(json.dumps(onset, indent=2, default=str))
        L.mark(exp, "done", onset=onset["onset_multiple"])
        status["ladder"] = onset
        reachable = [(k, dk) for k, dk in rungs if dk is not None]
        if not reachable:
            L.mark("E1L_formal_mp", "blocked-design", reason="no ladder rung within dispatch capability")
            return status
        chosen = next((dk for k, dk in reachable if onset["onset_multiple"] is not None and k >= onset["onset_multiple"]),
                      reachable[-1][1])
        exp = "E1L_formal_mp"
        formal = e1l.plan_trials(FORMAL_DELAYS, 5, seed=20261205, prefix="formal")
        L.mark(exp, "running", design=chosen.to_dict())
        res = e1l.run_campaign(None, chosen, formal, out_dir=ROOT / exp, model_id=mid, conditioner_prompt=prompt,
                               probe_prompt=prompt, ledger=L, exp_id=exp,
                               trial_fn=make_trial_fn(L, exp, ROOT / exp / "warmup.jsonl"))
        eff = e1l.cell_effects(res)
        v = e1l.verdict(eff, e1l.regime_ok(res, chosen))
        (ROOT / exp / "analysis.json").write_text(json.dumps({"effects": eff, "verdict": v}, indent=2, default=str))
        if L.state["experiments"].get(exp, {}).get("status") == "running":
            L.mark(exp, "done", verdict=v["verdict"])
        status["formal"] = v
    except StopAWS as exc:
        L.state["blocker"] = {"utc": datetime.now(timezone.utc).isoformat(), "detail": str(exc)}
        L.save()
        status["blocker"] = str(exc)
    return status


if __name__ == "__main__":  # pragma: no cover
    print(json.dumps(run_all(), indent=2, default=str))
