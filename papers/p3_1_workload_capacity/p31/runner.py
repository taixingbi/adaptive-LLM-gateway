"""Gated, resumable P3.1 runner.

    python -m p31.runner preflight                     # reads only: identity, quotas, rolling usage, other traffic, clock
    python -m p31.runner a0 [--workloads W1,W2]        # BILLABLE: workload calibration (actual token counts), freeze per workload
    python -m p31.runner sweep --workloads W1,W2       # BILLABLE: capacity sweep, one workload after another
    python -m p31.runner freeze                        # no AWS: pre-registered freeze rule -> frozen_design.json
    python -m p31.runner campaign                      # BILLABLE: 72 sessions; resumable; never repeats or shifts a session
    python -m p31.runner status

Every billable command requires approval.approved, approved_by, approved_utc and its own scope entry
(workload_calibration | sweep | campaign) in configs/p3_1.yaml; approval is re-read before every step/session.
Before every step or session: the worst case (all outputs = max_tokens) must fit every cap and the account's
rolling-24 h headroom (150M - 20M); other Bedrock traffic in the account is measured and recorded.
A heartbeat file (heartbeat.json: pid, time, stage) is rewritten every 15 s for the external watcher.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from p31 import paths
from p31.budget import Ledger, calibration_estimate
from p31.design import block_starts, design_hash, freeze_design, session_rows
from p31.sweep import capacity_result, classify, plan_next, step_summary
from p31.workload import WORKLOADS, ladder, load_config, quota_ceiling, segment_rows
from p3.runner import _append, _day, _jsonl, _session, _wait, account_tokens_24h, cw_fetch  # noqa: E402  (reused)

SCOPES = {"a0": "workload_calibration", "sweep": "sweep", "campaign": "campaign"}


class Blocked(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Gates and pure helpers (tested)
# ---------------------------------------------------------------------------
def approval_problems(cfg: dict, scope: str) -> list[str]:
    a = cfg.get("approval") or {}
    p = []
    if a.get("approved") is not True:
        p.append("approval.approved is not true")
    for k in ("approved_by", "approved_utc"):
        if not a.get(k):
            p.append(f"approval.{k} is empty")
    if scope not in (a.get("scope") or []):
        p.append(f"{scope} not in approval.scope")
    return p


def require(cfg: dict, scope: str) -> None:
    p = approval_problems(cfg, scope)
    if p:
        raise Blocked("billable run refused: " + "; ".join(p) + " (configs/p3_1.yaml)")


def run_dir() -> Path:
    return paths.RUNS_DIR / "p3_1"


def effective_cfg(cfg: dict, frozen: dict | None) -> dict:
    """Config with the A0-frozen padding/points (the YAML keeps the pre-registered candidates)."""
    out = json.loads(json.dumps(cfg))
    for w, f in (frozen or {}).items():
        for k in ("padding_sentences", "points"):
            out["workloads"][w][k] = f[k]
    return out


def a0_check(s: dict, cfg: dict, w: str, *, max_tokens_stops: int) -> tuple[list[str], dict | None]:
    """Problems with one A0 run and, if any, the single pre-registered adjustment."""
    p, a0 = cfg["workloads"][w], cfg["workload_calibration"]
    probs = []
    inp, out_med, out_p99 = s["input_tokens_mean"], s["output_tokens"]["p50"], s["output_tokens"]["p99"]
    if s["n_ok"] != s["n_sent"] or s["n_sent"] == 0:
        probs.append(f"{s['n_sent'] - s['n_ok']} failed requests")
    if inp is None or abs(inp / p["input_target"] - 1) > a0["input_tolerance"]:
        probs.append(f"input tokens {inp} not within {a0['input_tolerance']:.0%} of {p['input_target']}")
    if out_med is None or abs(out_med / p["output_target"] - 1) > a0["output_tolerance"]:
        probs.append(f"output median {out_med} not within {a0['output_tolerance']:.0%} of {p['output_target']}")
    if out_p99 is not None and out_p99 > a0["output_p99_max_share_of_max_tokens"] * p["max_tokens"]:
        probs.append(f"output p99 {out_p99} above {a0['output_p99_max_share_of_max_tokens']:.0%} of max_tokens")
    if max_tokens_stops:
        probs.append(f"{max_tokens_stops} requests stopped at max_tokens")
    if not probs or inp is None or out_med is None:
        return probs, None
    per_sentence = max(1.0, (inp - 40) / p["padding_sentences"])          # ~40 tokens of instruction
    adj = {"padding_sentences": max(1, round((p["input_target"] - 40) / per_sentence)),
           "points": max(1, round(p["points"] * p["output_target"] / out_med))}
    return probs, adj


def a0_interpolate(hist: list[dict], target: float) -> int | None:
    """Amendment A2: second adjustment = points linearly interpolated between the last two measured attempts."""
    if len(hist) < 2:
        return None
    (p0, o0), (p1, o1) = [(h["points"], h["summary"]["output_tokens"]["p50"]) for h in hist[-2:]]
    if None in (o0, o1) or o1 == o0 or p1 == p0:
        return None
    return max(1, round(p0 + (target - o0) * (p1 - p0) / (o1 - o0)))


def slot_plan(first_start: float, cfg: dict, design: dict, done: dict[int, str], now: float,
              reschedule: dict[int, float] | None = None) -> list[tuple[int, float, str]]:
    """[(session index, start, run|missed)] for sessions not yet recorded, in start order. Never shifts a session,
    except those listed in an owner-approved reschedule (amendment A4), which start at their rescheduled time."""
    c = cfg["campaign"]
    out = []
    n = len(design["schedule"]) // c["blocks"]
    for s in design["schedule"]:
        i = s["index"]
        if i in done:
            continue
        S = first_start + design["block_starts_s"][s["block"]] + (i % n) * c["slot_s"]
        if reschedule and i in reschedule:
            S = float(reschedule[i])
        out.append((i, S, "missed" if now > S + c["late_start_tolerance_s"] else "run"))
    return sorted(out, key=lambda x: x[1])


def load_reschedule(d: Path) -> dict[int, float]:
    """Amendment A4: {session index: new start ts} from reschedule.json (absent = original schedule)."""
    p = d / "reschedule.json"
    return {int(k): float(v) for k, v in json.loads(p.read_text())["start_ts"].items()} if p.exists() else {}


def done_status(rows: list[dict], reschedule: dict[int, float]) -> dict[int, str]:
    """Latest status per session. For a rescheduled session only records of its rescheduled run count, so the
    original blocked/missed record does not hide it and a rescheduled run is attempted exactly once."""
    return {r["index"]: r["status"] for r in rows if not (r["index"] in reschedule and not r.get("rescheduled"))}


def unit_worst(cfg: dict, rows: list[dict]) -> dict:
    pr = cfg["pricing_usd_per_million"]
    tok = usd = 0.0
    for r in rows:
        p = cfg["workloads"][r["workload"]]
        tok += p["input_target"] * 1.05 + p["max_tokens"]
        usd += p["input_target"] * 1.05 / 1e6 * pr["input"] + p["max_tokens"] / 1e6 * pr["output"]
    return {"requests": len(rows), "tokens": tok, "usd": usd}


def other_traffic(cw_rows: list[dict], start: float, end: float) -> dict:
    """Other Bedrock invocations in the account in [start, end): account total minus this model's profile."""
    def tot(label):
        return sum(r["value"] for r in cw_rows if r["label"] == label
                   and start <= datetime.fromisoformat(r["ts"]).timestamp() < end)
    acc, prof = tot("account_Invocations"), tot("profile_Invocations")
    tin = tot("account_InputTokenCount") + tot("account_OutputTokenCount") - tot("profile_InputTokenCount") - tot("profile_OutputTokenCount")
    return {"other_invocations": acc - prof, "other_tokens": tin, "account_invocations": acc, "profile_invocations": prof}


class Heartbeat:
    """Rewrites heartbeat.json every `every` s: {pid, ts, utc, stage, unit}. The watcher alerts on age or a dead pid."""

    def __init__(self, path: Path, every: float = 15.0) -> None:
        self.path, self.every, self.state = path, every, {"stage": "start", "unit": None}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def set(self, **kw) -> None:
        self.state.update(kw)
        self.beat()

    def beat(self) -> None:
        now = time.time()
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"pid": os.getpid(), "ts": now, "utc": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                                   **self.state}))
        os.replace(tmp, self.path)

    def _loop(self) -> None:
        while not self._stop.wait(self.every):
            self.beat()

    def __enter__(self):
        self.beat()
        self._t.start()
        return self

    def __exit__(self, *exc):
        self.state["stage"] = "exited" if exc[0] is None else f"crashed: {exc[0].__name__}"
        self.beat()
        self._stop.set()


# ---------------------------------------------------------------------------
# AWS stages
# ---------------------------------------------------------------------------
def _frozen_workloads() -> dict:
    p = run_dir() / "workloads_frozen.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _guard(cfg: dict, led: Ledger, s, worst: dict, what: str) -> float | None:
    try:
        acc = account_tokens_24h(cfg, s)
    except Exception as exc:  # noqa: BLE001
        acc = None
        led.note(kind="cloudwatch_error", error=str(exc)[:200])
    probs = led.check(requests=worst["requests"], worst_tokens=worst["tokens"], worst_usd=worst["usd"],
                      day=_day(), now=time.time(), account_24h_tokens=acc)
    if probs:
        led.note(kind="stop", unit=what, reason=probs)
        raise Blocked(f"{what}: {probs} (account rolling 24 h: {acc})")
    return acc


def _others_recent(cfg: dict, s) -> dict:  # pragma: no cover - AWS
    now = time.time()
    rows = cw_fetch(cfg, now - cfg["safety"]["other_traffic_lookback_s"], now, s)
    return other_traffic(rows, now - cfg["safety"]["other_traffic_lookback_s"], now)


def preflight(cfg: dict) -> dict:  # pragma: no cover - AWS
    s = _session(cfg)
    ident = s.client("sts").get_caller_identity()
    sq = s.client("service-quotas")
    codes = {"tpm": "L-DC7FF66C", "rpm": "L-3F110E0F", "model_tokens_per_day": "L-D2912E70",
             "cross_model_tokens_per_day": "L-E3F10727"}
    applied = {k: sq.get_service_quota(ServiceCode="bedrock", QuotaCode=c)["Quota"]["Value"] for k, c in codes.items()}
    used24 = account_tokens_24h(cfg, s)
    ms = s.client("cloudwatch").list_metrics(Namespace="AWS/Bedrock", MetricName="Invocations", RecentlyActive="PT3H")["Metrics"]
    others = sorted({d["Value"] for m in ms for d in m["Dimensions"] if d["Name"] == "ModelId"} - {cfg["model_id"]})
    clock = subprocess.run(["chronyc", "tracking"], capture_output=True, text=True).stdout if Path("/usr/bin/chronyc").exists() else ""
    cal = calibration_estimate(cfg)
    guard = cfg["applied_quotas"]["cross_model_tokens_per_day"] - cfg["safety"]["cross_model_headroom_tokens"]
    checks = {"account": ident["Account"] == cfg["account"],
              "role": f":assumed-role/{cfg['expected_role']}/" in ident["Arn"],
              "region": s.region_name == cfg["source_region"],
              "quotas_match": all(applied[k] == cfg["applied_quotas"][k] for k in codes),
              "no_other_bedrock_models_3h": not others,
              "clock_synced": ("Leap status     : Normal" in clock) if clock else False,
              "cpu_count": (os.cpu_count() or 1) >= cfg["client"]["worker_processes"]}
    out = {"utc": datetime.now(timezone.utc).isoformat(), "arn": ident["Arn"], "applied_quotas": applied,
           "account_tokens_last_24h": used24, "guard_tokens": guard, "other_models_active_3h": others,
           "calibration_day_fits_now": {",".join(d): used24 + sum(cal["per_workload"][w]["tokens_worst"] for w in d) <= guard
                                        for d in cfg["calibration_days"]},
           "clock": clock[:400], "checks": checks, "ok": all(checks.values())}
    p = run_dir() / f"preflight-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str))
    return out


def _start_at(lead_s: float = 45.0, prev: float | None = None, period: float = 0.0) -> float:
    t = math.ceil((time.time() + lead_s) / 10) * 10.0
    return max(t, prev + period) if prev else t


def a0(cfg: dict, workloads: list[str]) -> dict:  # pragma: no cover - AWS
    from p31.session import run_unit

    require(cfg, SCOPES["a0"])
    d = run_dir()
    led = Ledger(d / "ledger.json", cfg)
    led.s["ec2_started_utc"] = led.s.get("ec2_started_utc") or datetime.now(timezone.utc).isoformat()
    s = _session(cfg)
    frozen = _frozen_workloads()
    res = {}
    with Heartbeat(d / "heartbeat.json", cfg["safety"]["heartbeat_s"]) as hb:
        for w in workloads:
            done_attempts = [r for r in _jsonl(d / "a0.jsonl") if r["workload"] == w]   # resume, never re-run an attempt
            for attempt in range(len(done_attempts), 1 + cfg["workload_calibration"]["max_adjustments"]):
                if w in frozen:
                    break
                ecfg = effective_cfg(cfg, _jsonl(d / "a0_adjustments.jsonl") and
                                     {a["workload"]: a["adjusted"] for a in _jsonl(d / "a0_adjustments.jsonl")})
                a = ecfg["workload_calibration"]
                rows = segment_rows(workload=w, phase="a0", rate=a["rate_rps"], duration_s=a["requests"] / a["rate_rps"],
                                    start=0, n_prompts=cfg["common"]["prompts"])
                worst = unit_worst(ecfg, rows)
                _guard(ecfg, led, s, worst, f"a0 {w}")
                require(load_config(), SCOPES["a0"])
                S = _start_at()
                hb.set(stage="a0", unit=f"{w}#{attempt}", start_ts=S)
                prefix = d / "a0" / f"{w}-{attempt}"
                meta = run_unit({"cfg": ecfg, "unit": f"a0-{w}-{attempt}", "start_ts": S, "rows": rows, "drain_max_s": 120}, prefix)
                ev = _jsonl(Path(f"{prefix}.requests.jsonl"))
                led.record(ev, day=_day(S))
                summ = step_summary(ev, _jsonl(Path(f"{prefix}.samples.jsonl")), slo=ecfg["workloads"][w]["slo"],
                                    rate=a["rate_rps"], steady_s=a["requests"] / a["rate_rps"], phase="a0")
                stops = sum(1 for e in ev if e.get("stop_reason") == "max_tokens")
                probs, adj = a0_check(summ, ecfg, w, max_tokens_stops=stops)
                rec = {"workload": w, "attempt": attempt, "summary": summ, "problems": probs, "meta_stop": meta.get("stop_reason"),
                       "padding_sentences": ecfg["workloads"][w]["padding_sentences"], "points": ecfg["workloads"][w]["points"]}
                _append(d / "a0.jsonl", rec)
                if meta.get("stop_reason"):
                    raise Blocked(f"hard stop: {meta['stop_reason']}")
                if not probs:
                    frozen[w] = {"padding_sentences": rec["padding_sentences"], "points": rec["points"],
                                 "input_tokens_mean": summ["input_tokens_mean"], "output_tokens_mean": summ["output_tokens_mean"],
                                 "output_tokens_p99": summ["output_tokens"]["p99"], "frozen_utc": datetime.now(timezone.utc).isoformat()}
                    (d / "workloads_frozen.json").write_text(json.dumps(frozen, indent=1))
                    break
                if adj and attempt >= 1:                                         # A2: interpolate the second adjustment
                    hist_w = [r for r in _jsonl(d / "a0.jsonl") if r["workload"] == w]
                    ip = a0_interpolate(hist_w, ecfg["workloads"][w]["output_target"])
                    if ip is not None:
                        adj = {**adj, "points": ip, "rule": "A2 interpolation"}
                if adj and attempt < cfg["workload_calibration"]["max_adjustments"]:
                    _append(d / "a0_adjustments.jsonl", {"workload": w, "after_attempt": attempt, "problems": probs, "adjusted": adj})
                else:
                    raise Blocked(f"A0 {w} failed after the allowed adjustment: {probs}")
            res[w] = frozen.get(w)
    return res


def sweep(cfg: dict, workloads: list[str]) -> dict:  # pragma: no cover - AWS
    from p31.session import run_unit

    require(cfg, SCOPES["sweep"])
    d = run_dir()
    frozen = _frozen_workloads()
    missing = [w for w in workloads if w not in frozen]
    if missing:
        raise Blocked(f"A0 not frozen for {missing}")
    ecfg = effective_cfg(cfg, frozen)
    led = Ledger(d / "ledger.json", cfg)
    s = _session(cfg)
    cal = calibration_estimate(ecfg)
    caps = json.loads((d / "capacity.json").read_text()) if (d / "capacity.json").exists() else {}
    with Heartbeat(d / "heartbeat.json", cfg["safety"]["heartbeat_s"]) as hb:
        for w in workloads:
            if caps.get(w, {}).get("complete"):
                continue
            acc = account_tokens_24h(cfg, s)
            guard = cfg["applied_quotas"]["cross_model_tokens_per_day"] - cfg["safety"]["cross_model_headroom_tokens"]
            hist = [h for h in _jsonl(d / "steps.jsonl") if h["workload"] == w]
            if not hist and acc + cal["per_workload"][w]["tokens_worst"] > guard:
                raise Blocked(f"sweep {w} not started: rolling 24 h {acc / 1e6:.1f}M + worst case "
                              f"{cal['per_workload'][w]['tokens_worst'] / 1e6:.1f}M > {guard / 1e6:.0f}M; wait for usage to age out")
            ceil = quota_ceiling(ecfg, w, frozen[w]["input_tokens_mean"])
            lad = ladder(ecfg, w, ceil["rps"])
            prev_S = hist[-1]["start_ts"] if hist else None
            while True:
                nxt = plan_next([{"rate": h["rate"], "kind": h["kind"], "status": h["status"]} for h in hist], lad, ecfg)
                if nxt["action"] == "done":
                    break
                require(load_config(), SCOPES["sweep"])
                rows = segment_rows(workload=w, phase="measure", rate=nxt["rate"], duration_s=nxt["steady_s"], start=0,
                                    ramp_s=ecfg["sweep"]["ramp_s"], n_prompts=cfg["common"]["prompts"])
                worst = unit_worst(ecfg, rows)
                acc = _guard(ecfg, led, s, worst, f"sweep {w} {nxt['rate']}")
                others = _others_recent(cfg, s)
                S = _start_at(45, prev_S, ecfg["sweep"]["step_period_s"])
                k = len(hist)
                hb.set(stage="sweep", unit=f"{w} step {k} {nxt['rate']} RPS", start_ts=S)
                prefix = d / "sweep" / w / f"step{k:02d}"
                meta = run_unit({"cfg": ecfg, "unit": f"sweep-{w}-{k}", "start_ts": S, "rows": rows,
                                 "drain_max_s": ecfg["sweep"]["drain_max_s"]}, prefix)
                ev = _jsonl(Path(f"{prefix}.requests.jsonl"))
                led.record(ev, day=_day(S))
                summ = step_summary(ev, _jsonl(Path(f"{prefix}.samples.jsonl")), slo=ecfg["workloads"][w]["slo"],
                                    rate=nxt["rate"], steady_s=nxt["steady_s"])
                status, why = classify(summ, ecfg)
                if meta.get("crashed"):
                    status, why = "client_invalid", ["dispatch process crashed"]
                h = {"workload": w, "step": k, "rate": nxt["rate"], "kind": nxt["kind"], "steady_s": nxt["steady_s"],
                     "start_ts": S, "status": status, "why": why, "summary": summ, "account_24h_before": acc,
                     "other_traffic_before": others, "meta": {f: meta.get(f) for f in ("stop_reason", "phase_abort", "n_sent", "crashed")}}
                _append(d / "steps.jsonl", h)
                hist.append(h)
                prev_S = S
                print(f"[P3.1] sweep {w} step {k} {nxt['kind']} {nxt['rate']} RPS: {status} {why}", flush=True)
                if meta.get("stop_reason"):
                    raise Blocked(f"hard stop: {meta['stop_reason']}")
            caps[w] = capacity_result([{"rate": h["rate"], "kind": h["kind"], "status": h["status"]} for h in hist], lad, ecfg, ceil)
            (d / "capacity.json").write_text(json.dumps(caps, indent=1))
            print(f"[P3.1] capacity {w}: {caps[w]}", flush=True)
    return caps


def freeze(cfg: dict) -> dict:
    d = run_dir()
    caps = json.loads((d / "capacity.json").read_text()) if (d / "capacity.json").exists() else {}
    if not all(caps.get(w, {}).get("complete") and caps[w].get("c_ref_rps") for w in WORKLOADS):
        raise Blocked(f"capacity not established for every workload: {caps}")
    frozen = _frozen_workloads()
    c_ref = {w: caps[w]["c_ref_rps"] for w in WORKLOADS}
    e2e = {}                                                                # A1: worst passing-step E2E p95 up to C_ref
    for h in _jsonl(d / "steps.jsonl"):
        v = (h.get("summary") or {}).get("e2e_ms", {}).get("p95")
        if h["status"] == "pass" and v is not None and h["rate"] <= c_ref[h["workload"]] + 1e-9:
            e2e[h["workload"]] = max(e2e.get(h["workload"], 0.0), v)
    des = freeze_design(effective_cfg(cfg, frozen), c_ref, frozen, e2e)
    des["capacity"] = caps
    des["frozen_utc"] = datetime.now(timezone.utc).isoformat()
    (d / "frozen_design.json").write_text(json.dumps(des, indent=1, default=str))
    return {k: v for k, v in des.items() if k != "schedule"}


def campaign(cfg: dict) -> dict:  # pragma: no cover - AWS
    from p31.analysis import session_summary
    from p31.session import run_unit

    require(cfg, SCOPES["campaign"])
    d = run_dir()
    des = json.loads((d / "frozen_design.json").read_text())
    if not des.get("feasible"):
        raise Blocked(f"design infeasible: {des.get('why')}")
    if design_hash({k: des[k] for k in ("rates_rps", "measure_s", "block_starts_s", "schedule")}) != des["design_hash"]:
        raise Blocked("frozen_design.json was changed after freezing")
    ecfg = effective_cfg(cfg, _frozen_workloads())
    c = ecfg["campaign"]
    camp_p = d / "campaign.json"
    if camp_p.exists():
        camp = json.loads(camp_p.read_text())
    else:
        first = math.ceil((time.time() + 900) / 3600) * 3600.0                 # next UTC hh:00 at least 15 min ahead
        camp = {"first_start_ts": first, "created_utc": datetime.now(timezone.utc).isoformat(), "design_hash": des["design_hash"]}
        camp_p.write_text(json.dumps(camp, indent=1))
    led = Ledger(d / "ledger.json", cfg)
    s = _session(cfg)
    aborted_run = 0
    with Heartbeat(d / "heartbeat.json", cfg["safety"]["heartbeat_s"]) as hb:
        while True:
            resched = load_reschedule(d)
            done = done_status(_jsonl(d / "sessions.jsonl"), resched)
            plan = slot_plan(camp["first_start_ts"], ecfg, des, done, time.time(), resched)
            if not plan:
                break
            i, S, action = plan[0]
            sess = {**des["schedule"][i], **({"rescheduled": True} if i in resched else {})}
            if action == "missed":
                _append(d / "sessions.jsonl", {"index": i, **sess, "start_ts": S, "status": "missed",
                                                "recorded_utc": datetime.now(timezone.utc).isoformat()})
                continue
            hb.set(stage="campaign: waiting", unit=f"s{i:02d} {sess['condition']}", start_ts=S)
            _wait(S - c["probe"]["duration_s"] - 60)
            require(load_config(), SCOPES["campaign"])                      # approval can be withdrawn at any time
            rows = session_rows(ecfg, sess, des["rates_rps"][sess["condition"]], des["measure_s"])
            worst = unit_worst(ecfg, rows)
            try:
                acc = _guard(ecfg, led, s, worst, f"session {i}")
            except Blocked as exc:
                _append(d / "sessions.jsonl", {"index": i, **sess, "start_ts": S, "status": "blocked", "why": str(exc)})
                raise
            others = _others_recent(cfg, s)
            hb.set(stage="campaign: running", unit=f"s{i:02d} {sess['condition']}", start_ts=S)
            prefix = d / "sessions" / f"s{i:02d}"
            meta = run_unit({"cfg": ecfg, "unit": f"s{i:02d}", "start_ts": S, "rows": rows, "drain_max_s": c["drain_max_s"]}, prefix)
            ev = _jsonl(Path(f"{prefix}.requests.jsonl"))
            led.record(ev, day=_day(S))
            summ = session_summary(ev, _jsonl(Path(f"{prefix}.samples.jsonl")), ecfg, sess, des)
            status = "crashed" if meta.get("crashed") else "aborted" if (meta.get("stop_reason") or meta.get("phase_abort")) else "completed"
            _append(d / "sessions.jsonl", {"index": i, **sess, "start_ts": S, "status": status, "account_24h_before": acc,
                                           "other_traffic_before": others,
                                           "meta": {f: meta.get(f) for f in ("stop_reason", "phase_abort", "n_sent", "n_cap_skipped",
                                                                             "dispatcher_start_late_s", "drain_incomplete", "crashed")},
                                           "summary": summ, "completed_utc": datetime.now(timezone.utc).isoformat()})
            print(f"[P3.1] s{i:02d} {sess['condition']} {status} ttft_p50={summ['measure']['ttft_ms']['p50']} "
                  f"att={summ['measure']['slo_attainment']} 429={summ['measure']['n_429']} other={others['other_invocations']}", flush=True)
            if meta.get("stop_reason"):
                led.note(kind="stop", unit=i, reason=meta["stop_reason"])
                raise Blocked(f"hard stop: {meta['stop_reason']}")
            aborted_run = aborted_run + 1 if status != "completed" else 0
            if aborted_run >= cfg["safety"]["stop_campaign_after_aborted_sessions"]:
                raise Blocked(f"{aborted_run} consecutive aborted sessions")
            hb.set(stage="campaign: cloudwatch", unit=f"s{i:02d}")
            _wait(S + c["cloudwatch_fetch_after_s"])
            try:
                cw = cw_fetch(cfg, S - 60, S + c["slot_s"] - 120, s)
                (d / "cloudwatch").mkdir(parents=True, exist_ok=True)
                (d / "cloudwatch" / f"s{i:02d}.json").write_text(json.dumps(cw))
                _append(d / "isolation.jsonl", {"index": i, "start_ts": S, **other_traffic(cw, S - 60, S + 900)})
                led.s["cloudwatch_usd"] += 40 * cfg["cloudwatch_usd_per_metric"]
                led.save()
            except Exception as exc:  # noqa: BLE001 - CloudWatch must never stop the measurement
                led.note(kind="cloudwatch_error", unit=i, error=str(exc)[:200])
    return {"sessions": len(_jsonl(d / "sessions.jsonl"))}


def status(cfg: dict) -> dict:
    d = run_dir()
    sess = _jsonl(d / "sessions.jsonl")
    hb = json.loads((d / "heartbeat.json").read_text()) if (d / "heartbeat.json").exists() else None
    return {"approval": {k: approval_problems(cfg, v) for k, v in SCOPES.items()},
            "a0_frozen": sorted(_frozen_workloads()), "steps": len(_jsonl(d / "steps.jsonl")),
            "capacity": json.loads((d / "capacity.json").read_text()) if (d / "capacity.json").exists() else {},
            "design_frozen": (d / "frozen_design.json").exists(),
            "sessions": {st: sum(1 for r in sess if r["status"] == st) for st in {r["status"] for r in sess}},
            "heartbeat_age_s": (time.time() - hb["ts"]) if hb else None, "heartbeat": hb}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["preflight", "a0", "sweep", "freeze", "campaign", "status"])
    ap.add_argument("--workloads", default=",".join(WORKLOADS))
    a = ap.parse_args(argv)
    cfg = load_config()
    ws = [w for w in a.workloads.split(",") if w]
    try:
        out = {"preflight": lambda: preflight(cfg), "a0": lambda: a0(cfg, ws), "sweep": lambda: sweep(cfg, ws),
               "freeze": lambda: freeze(cfg), "campaign": lambda: campaign(cfg), "status": lambda: status(cfg)}[a.cmd]()
        print(json.dumps(out, indent=1, default=str))
        return 0 if a.cmd != "preflight" or out["ok"] else 2
    except Blocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
