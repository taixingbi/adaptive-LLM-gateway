"""E1-L executor: paired-burst reservation probe trials, pilot -> gate -> formal.

Decision rules (pre-declared 2026-12-05, before any E1-L data):

Per probe delay, effect = mean over repetitions of (probe throttle fraction
M_hi - M_lo), with a t-based 95% CI (df = reps - 1), MDE = 0.19.
  present       CI lower bound > 0 and mean >= MDE
  absent        CI upper bound < MDE
  inconclusive  otherwise (including reps < 2)

Hypothesis verdicts (only if the operating-regime check passes: in M_hi
trials the conditioner reservations reached >= 1.1 x Q and no validity flag):
  H0         absent at every delay
  H1         present 'during', absent at every post-completion delay
  H2_bucket  present 'during' and at 0 s, absent at >= 15 s
  H2_window  present 'during' and through 30 s, absent at 60 s
Anything else is reported as "pattern not matching any hypothesis".
The pilot gate uses the same rule on its delays ('during', 0 s): proceed to
the formal sweep if any effect is present or if every pilot cell is absent
with a valid operating regime (a clean null is also informative); stop and
diagnose if the regime check or validity fails.
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, stdev

from slc.reservation.analysis import T_975
from slc.reservation.client import invoke_stream
from slc.reservation.probe import ProbeDesign

MDE = 0.19
INFER = {"temperature": 0.0, "topP": 1.0}


@dataclass
class TrialSpec:
    trial_id: str
    arm: str  # M_lo | M_hi
    delay: str | float  # "during" or seconds after last conditioner completed
    rep: int
    order_index: int


def plan_trials(delays: list, reps: int, *, seed: int, prefix: str) -> list[TrialSpec]:
    """Randomized: delay order shuffled per rep; arm order shuffled per (delay, rep)."""
    rng = random.Random(f"e1l:{seed}:{prefix}")
    out: list[TrialSpec] = []
    k = 0
    for rep in range(1, reps + 1):
        ds = list(delays)
        rng.shuffle(ds)
        for dl in ds:
            arms = ["M_lo", "M_hi"]
            rng.shuffle(arms)
            for arm in arms:
                out.append(TrialSpec(f"{prefix}-r{rep}-{dl}-{arm}", arm, dl, rep, k))
                k += 1
    return out


def run_trial(client, design: ProbeDesign, spec: TrialSpec, *, model_id: str, conditioner_prompt: str, probe_prompt: str,
              out_path: Path, align_to_minute: bool = True, during_wait_s: float = 5.0, clock=time.time,
              sleep=time.sleep) -> dict:
    """One trial: conditioner burst, then probe burst at the specified delay."""
    if align_to_minute:
        now = clock()
        sleep((60.0 - (now % 60.0)) + 1.0 if now % 60.0 > 1.0 else 1.0 - (now % 60.0))
    m = design.m_hi if spec.arm == "M_hi" else design.m_lo
    t0 = clock()
    lock = threading.Lock()
    events: list[dict] = []
    started = {"cond": 0}
    go_cond, go_probe = threading.Event(), threading.Event()

    def work(role: str, k: int, mt: int, prompt: str, gate: threading.Event) -> None:
        gate.wait()
        if role == "conditioner":
            with lock:
                started["cond"] += 1
        ev = invoke_stream(client, model_id=model_id, prompt=prompt, max_tokens=mt, inference_config=INFER, burndown_rate=1.0,
                           meta={"trial_id": spec.trial_id, "arm": spec.arm, "delay": str(spec.delay), "rep": spec.rep,
                                 "role": role, "seq": k, "scheduled_t": 0.0, "planned_input_tokens": design.input_tokens},
                           clock=clock)
        ev["t"] = ev["start_ts"] - t0
        with lock:
            events.append(ev)
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, default=str) + "\n")

    cond = [threading.Thread(target=work, args=("conditioner", k, m, conditioner_prompt, go_cond), daemon=True)
            for k in range(design.n_conditioner)]
    probe = [threading.Thread(target=work, args=("probe", k, design.probe_max_tokens, probe_prompt, go_probe), daemon=True)
             for k in range(design.n_probe)]
    for th in cond + probe:
        th.start()
    go_cond.set()
    if spec.delay == "during":
        deadline = clock() + during_wait_s
        while started["cond"] < design.n_conditioner and clock() < deadline:
            sleep(0.005)
        probe_release = clock()
        go_probe.set()
    else:
        for th in cond:
            th.join(timeout=600)
        sleep(float(spec.delay))
        probe_release = clock()
        go_probe.set()
    for th in cond + probe:
        th.join(timeout=600)
    return trial_metrics(events, design, spec, probe_release - t0)


def trial_metrics(events: list[dict], design: ProbeDesign, spec: TrialSpec, probe_release_s: float) -> dict:
    cond = [e for e in events if e["role"] == "conditioner"]
    prob = [e for e in events if e["role"] == "probe"]

    def frac(xs):
        return sum(1 for e in xs if e.get("throttled")) / len(xs) if xs else None

    causes: dict[str, int] = {}
    for e in events:
        if e.get("throttled"):
            c = e.get("throttle_cause") or "unknown"
            causes[c] = causes.get(c, 0) + 1
    starts = sorted(e["start_ts"] for e in cond) or [0.0]
    ends = sorted(e["end_ts"] for e in cond if e.get("end_ts")) or [0.0]
    durs = sorted(e["e2e_ms"] / 1000 for e in cond if e.get("success"))
    out_tok = {r: [e["output_tokens"] for e in xs if e.get("success")] for r, xs in (("conditioner", cond), ("probe", prob))}
    succ_res = sum(e["nominal_reservation"] for e in cond if e.get("success") or not e.get("throttled"))
    n_thr = sum(causes.values())
    return {
        **asdict(spec),
        "probe_throttle": frac(prob),
        "conditioner_throttle": frac(cond),
        "throttle_causes": causes,
        "unknown_cause_share": (causes.get("unknown", 0) / n_thr) if n_thr else 0.0,
        "dispatch_spread_s": starts[-1] - starts[0],
        "conditioner_duration_p50_s": durs[len(durs) // 2] if durs else None,
        "conditioner_last_end_s": ends[-1] - starts[0],
        "probe_release_s": probe_release_s,
        "conditioner_reserved_admitted": succ_res,
        "mean_output_conditioner": mean(out_tok["conditioner"]) if out_tok["conditioner"] else None,
        "mean_output_probe": mean(out_tok["probe"]) if out_tok["probe"] else None,
        "other_errors": sum(1 for e in events if e.get("error_code") and not e.get("throttled")),
        "daily_quota": any(e.get("daily_quota_exhausted") for e in events),
        "input_tokens": sum(int(e.get("input_tokens") or 0) for e in events),
        "output_tokens": sum(int(e.get("output_tokens") or 0) for e in events),
        "requests": len(events),
    }


def trial_validity(m: dict, *, max_spread_fraction: float = 0.25, max_unknown: float = 0.10,
                   max_lo_cond_throttle: float = 0.05) -> list[str]:
    flags = []
    d = m.get("conditioner_duration_p50_s")
    if m["delay"] == "during" and d and m["dispatch_spread_s"] > max_spread_fraction * d:
        flags.append(f"dispatch spread {m['dispatch_spread_s']:.2f}s > {max_spread_fraction} x duration {d:.2f}s")
    if m["unknown_cause_share"] > max_unknown:
        flags.append(f"unknown throttle cause share {m['unknown_cause_share']:.2f}")
    if m["arm"] == "M_lo" and (m["conditioner_throttle"] or 0) > max_lo_cond_throttle:
        flags.append(f"control-arm conditioners throttled {m['conditioner_throttle']:.2f}")
    if m["throttle_causes"].get("rpm", 0) and m["arm"] == "M_lo":
        flags.append("rpm-cause throttles in control arm")
    if m["daily_quota"]:
        flags.append("daily quota")
    return flags


def cell_effects(trials: list[dict], *, mde: float = MDE) -> dict:
    """Per delay: paired (M_hi - M_lo) probe-throttle differences by rep."""
    by: dict[str, dict[int, dict[str, float]]] = {}
    for t in trials:
        if t.get("excluded"):
            continue
        by.setdefault(str(t["delay"]), {}).setdefault(t["rep"], {})[t["arm"]] = t["probe_throttle"]
    out = {}
    for dl, reps in by.items():
        diffs = [v["M_hi"] - v["M_lo"] for v in reps.values() if "M_hi" in v and "M_lo" in v
                 and v["M_hi"] is not None and v["M_lo"] is not None]
        n = len(diffs)
        cell = {"n": n, "diffs": diffs, "mean": mean(diffs) if diffs else None}
        if n >= 2:
            sd = stdev(diffs)
            half = T_975.get(n - 1, 1.96) * sd / math.sqrt(n)
            lo, hi = cell["mean"] - half, cell["mean"] + half
            cell.update({"sd": sd, "ci95": (lo, hi)})
            cell["status"] = "present" if lo > 0 and cell["mean"] >= mde else ("absent" if hi < mde else "inconclusive")
        else:
            cell["status"] = "inconclusive"
        out[dl] = cell
    return out


def regime_ok(trials: list[dict], design: ProbeDesign, *, hold_margin: float = 1.1) -> dict:
    hi = [t for t in trials if t["arm"] == "M_hi" and not t.get("excluded")]
    planned = design.n_conditioner * (design.input_tokens + design.m_hi)
    return {"planned_conditioner_reserved": planned, "q_tpm": design.q_tpm,
            "ok": planned >= hold_margin * design.q_tpm and bool(hi), "n_hi_trials": len(hi)}


def verdict(effects: dict, regime: dict) -> dict:
    if not regime["ok"]:
        return {"verdict": "NOT INTERPRETABLE", "reason": "operating regime check failed", "regime": regime}
    st = {k: v["status"] for k, v in effects.items()}

    def all_status(keys, s):
        return all(st.get(k) == s for k in keys if k in st) and any(k in st for k in keys)

    post = [k for k in st if k != "during"]
    num = lambda k: float(k)  # noqa: E731
    if all(s == "absent" for s in st.values()):
        v = "H0 supported (no measurable reservation effect at any delay)"
    elif st.get("during") == "present" and all_status(post, "absent"):
        v = "H1 supported (effect only while conditioners are in flight)"
    elif st.get("during") == "present" and st.get("0.0") == "present" and all_status([k for k in post if num(k) >= 15], "absent"):
        v = "H2_bucket supported (effect persists briefly after completion)"
    elif st.get("during") == "present" and all_status([k for k in post if num(k) <= 30], "present") and st.get("60.0") == "absent":
        v = "H2_window supported (effect persists within the minute)"
    elif any(s == "inconclusive" for s in st.values()):
        v = "INCONCLUSIVE (some delays inconclusive)"
    else:
        v = "pattern not matching any pre-declared hypothesis"
    return {"verdict": v, "cells": st, "regime": regime}


def pilot_gate(effects: dict, regime: dict, flags: list[str]) -> dict:
    if flags:
        return {"proceed": False, "reason": "validity failures", "flags": flags}
    if not regime["ok"]:
        return {"proceed": False, "reason": "operating regime not reached"}
    st = {k: v["status"] for k, v in effects.items()}
    if any(s == "present" for s in st.values()):
        return {"proceed": True, "reason": "effect measurable in pilot", "cells": st}
    if st and all(s == "absent" for s in st.values()):
        return {"proceed": True, "reason": "clean null in a valid regime (informative)", "cells": st}
    return {"proceed": True, "reason": "pilot inconclusive; formal repetitions needed for power", "cells": st}


# ---------------------------------------------------------------------------
# Campaign orchestration (resumable; ledger-guarded when a ledger is given)
# ---------------------------------------------------------------------------
def run_campaign(client, design: ProbeDesign, trials: list[TrialSpec], *, out_dir: Path, model_id: str,
                 conditioner_prompt: str, probe_prompt: str, cooldown_s: float = 150.0, align_to_minute: bool = True,
                 ledger=None, exp_id: str = "E1L", pricing: dict | None = None, sleep=time.sleep,
                 before_trial=None, trial_fn=None) -> list[dict]:
    """Run trials in order; skip trial_ids already in trials.jsonl (resume)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tpath = out_dir / "trials.jsonl"
    done = {}
    if tpath.exists():
        for line in tpath.read_text(encoding="utf-8").splitlines():
            if line.strip():
                t = json.loads(line)
                done[t["trial_id"]] = t
    results = list(done.values())
    tok = design.per_trial(design.m_hi)["consumed"]
    for spec in trials:
        if spec.trial_id in done:
            continue
        if before_trial is not None:
            before_trial(spec)
        if ledger is not None:
            p = pricing or {"input": 0.035, "output": 0.14}
            n = design.n_conditioner + design.n_probe
            cost = (tok - n * design.output_tokens) / 1e6 * p["input"] + n * design.output_tokens / 1e6 * p["output"]
            ok, why = ledger.check(requests=n, tokens=tok, cost_usd=cost, minutes=(cooldown_s + 90) / 60)
            if not ok:
                ledger.mark(exp_id, "stopped-budget", reason=why)
                break
        sleep(cooldown_s)
        m = (trial_fn or run_trial)(client, design, spec, model_id=model_id, conditioner_prompt=conditioner_prompt,
                      probe_prompt=probe_prompt, out_path=out_dir / "requests.jsonl", align_to_minute=align_to_minute,
                      sleep=sleep)
        m["validity_flags"] = trial_validity(m)
        m["excluded"] = bool(m["validity_flags"])
        m["completed_utc"] = datetime.now(timezone.utc).isoformat()
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(m, default=str) + "\n")
        results.append(m)
        if ledger is not None:
            ledger.record_usage(exp_id, requests=m["requests"], input_tokens=m["input_tokens"], output_tokens=m["output_tokens"])
        if m["daily_quota"]:
            raise SystemExit("daily quota exhausted during E1-L: stopped, no retry")
    return results


# ---------------------------------------------------------------------------
# Reservation ladder pilot (2026-12-05 deviation, before any E1-L data):
# simulation showed that an unknown provider burst allowance > 1.25 x TPM
# erases every effect at a single 1.2 x TPM rung. The pilot therefore climbs
# conditioner reservations through several multiples of TPM ("during" probe
# only, M_hi vs M_lo) to locate where reservation-induced throttling starts.
# ---------------------------------------------------------------------------
LADDER_MULTIPLES = (1.2, 2.0, 3.0)


def ladder_designs(base: ProbeDesign, *, n_max: int, multiples=LADDER_MULTIPLES, n_probe: int = 100) -> list[tuple[float, ProbeDesign | None]]:
    """For each target multiple of Q, the conditioner count that reserves it at M_hi.

    Returns (multiple, None) where the laptop's measured burst capability
    (n_max requests dispatched within spec) or 0.8 x RPM cannot reach it."""
    out = []
    per = base.input_tokens + base.m_hi
    for k in multiples:
        n1 = math.ceil(k * base.q_tpm / per)
        if n1 + n_probe > min(n_max, int(0.8 * base.q_rpm)):
            out.append((k, None))
            continue
        out.append((k, ProbeDesign(q_tpm=base.q_tpm, q_rpm=base.q_rpm, input_tokens=base.input_tokens, n_conditioner=n1,
                                   n_probe=n_probe, m_hi=base.m_hi, m_lo=base.m_lo, probe_max_tokens=base.probe_max_tokens,
                                   output_tokens=base.output_tokens)))
    return out


def ladder_onset(results_by_multiple: dict[float, list[dict]]) -> dict:
    """Smallest multiple whose 'during' cell is present (also uses conditioner throttling)."""
    summary = {}
    onset = None
    for k in sorted(results_by_multiple):
        trials = results_by_multiple[k]
        eff = cell_effects(trials)
        cond = {}
        for t in trials:
            if not t.get("excluded"):
                cond.setdefault(t["rep"], {})[t["arm"]] = t.get("conditioner_throttle")
        cdiff = [v["M_hi"] - v["M_lo"] for v in cond.values() if v.get("M_hi") is not None and v.get("M_lo") is not None]
        summary[k] = {"during": eff.get("during"), "conditioner_throttle_diff": cdiff}
        present = (eff.get("during") or {}).get("status") == "present" or (cdiff and min(cdiff) > 0.05)
        if present and onset is None:
            onset = k
    return {"onset_multiple": onset, "rungs": summary}
