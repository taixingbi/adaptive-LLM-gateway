"""Gated AWS executor for E1-R and the E2 pilot.

    python -m slc.capacity.runner preflight --session 1     # free/near-free reads: STS, Service Quotas, CloudWatch usage
    python -m slc.capacity.runner e1r --session 1           # E1-R blocks of session 1 (resumable)
    python -m slc.capacity.runner e2p                       # E2 pilot (12 windows)
    python -m slc.capacity.runner e1r --session 2           # E1-R blocks of session 2 + replacement blocks
    python -m slc.capacity.runner status

Nothing billable runs unless experiments/configs/capacity_campaign.yaml has
approval.approved: true with approved_by and approved_utc, the experiment is in
approval.scope, and the preflight of the same UTC day passed. The gate is
checked again before every trial.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from slc.capacity import budget, designs
from slc.paths import RUNS_DIR

ROOT = RUNS_DIR / "capacity"
APPROVAL_FIELDS = ("approved", "approved_by", "approved_utc")


class Blocked(RuntimeError):
    """Execution gate or safety rule refused the call."""


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------
def approval_problems(camp: dict, experiment: str) -> list[str]:
    a = camp.get("approval") or {}
    probs = []
    if a.get("approved") is not True:
        probs.append("approval.approved is not true")
    for k in ("approved_by", "approved_utc"):
        if not a.get(k):
            probs.append(f"approval.{k} is empty")
    if experiment not in (a.get("scope") or []):
        probs.append(f"{experiment} not in approval.scope")
    return probs


def require_approval(camp: dict, experiment: str) -> None:
    p = approval_problems(camp, experiment)
    if p:
        raise Blocked("billable run refused: " + "; ".join(p) + " (edit experiments/configs/capacity_campaign.yaml)")


# ---------------------------------------------------------------------------
# Campaign ledger (separate from the window-1/2 ledger; nothing is carried over)
# ---------------------------------------------------------------------------
class CampaignLedger:
    def __init__(self, camp: dict, path: Path | None = None) -> None:
        self.camp = camp
        self.path = path or ROOT / camp["campaign"] / "ledger.json"
        if self.path.exists():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.state = {"campaign": camp["campaign"], "totals": {"requests": 0, "input_tokens": 0, "output_tokens": 0,
                                                                   "cost_usd": 0.0, "other_cost_usd": 0.0},
                          "by_utc_day": {}, "experiments": {}, "events": []}

    def tokens(self) -> int:
        t = self.state["totals"]
        return t["input_tokens"] + t["output_tokens"]

    def day_tokens(self, day: str) -> int:
        return self.state["by_utc_day"].get(day, 0)

    def check(self, *, requests: int, tokens: int, cost: float, day: str, other_usage_today: float = 0.0) -> list[str]:
        caps, t = self.camp["proposed_caps"], self.state["totals"]
        q = self.camp["applied_quotas"]
        out = []
        if t["requests"] + requests > caps["requests_total"]:
            out.append("requests cap")
        if self.tokens() + tokens > caps["tokens_total"]:
            out.append("token cap")
        if t["cost_usd"] + t["other_cost_usd"] + cost > caps["cost_usd"]:
            out.append("cost cap")
        if self.day_tokens(day) + tokens > caps["tokens_per_utc_day"]:
            out.append("per-UTC-day token cap")
        if other_usage_today + self.day_tokens(day) + tokens > q["cross_model_tokens_per_day"] - self.camp["safety"]["min_cross_model_headroom_tokens"]:
            out.append("cross-model daily quota headroom")
        return out

    def record(self, exp: str, events: list[dict], *, day: str) -> dict:
        pr = self.camp["pricing_usd_per_million"]
        tin = sum(int(e.get("input_tokens") or 0) for e in events)
        tout = sum(int(e.get("output_tokens") or 0) for e in events)
        cost = tin / 1e6 * pr["input"] + tout / 1e6 * pr["output"]
        t = self.state["totals"]
        t["requests"] += len(events)
        t["input_tokens"] += tin
        t["output_tokens"] += tout
        t["cost_usd"] += cost
        self.state["by_utc_day"][day] = self.state["by_utc_day"].get(day, 0) + tin + tout
        u = self.state["experiments"].setdefault(exp, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
        u["requests"] += len(events)
        u["input_tokens"] += tin
        u["output_tokens"] += tout
        u["cost_usd"] += cost
        self.save()
        return {"requests": len(events), "input_tokens": tin, "output_tokens": tout, "cost_usd": cost}

    def note(self, **kw) -> None:
        self.state["events"].append({"utc": datetime.now(timezone.utc).isoformat(), **kw})
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, default=str), encoding="utf-8")
        tmp.replace(self.path)


# ---------------------------------------------------------------------------
# Safety rules (pure functions, tested)
# ---------------------------------------------------------------------------
HARD_STOP_CODES = ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException")


def hard_stop(events: list[dict]) -> str | None:
    for e in events:
        if e.get("daily_quota_exhausted"):
            return "daily token quota exhausted"
        if e.get("error_code") in HARD_STOP_CODES:
            return f"credentials: {e['error_code']}"
    return None


def safety_action(trial_summary: dict, history: list[str], safety: dict) -> str:
    """'continue' | 'pause' | 'stop' after a trial. history: previous actions (most recent last)."""
    if (trial_summary.get("throttle_share") or 0) > safety["stop_if_trial_429_share_over"]:
        return "stop"
    if (trial_summary.get("capacity_503_share") or 0) > safety["pause_if_trial_503_share_over"]:
        recent = history[-(safety["stop_if_consecutive_trials_over"] - 1):] if safety["stop_if_consecutive_trials_over"] > 1 else []
        if len(recent) == safety["stop_if_consecutive_trials_over"] - 1 and all(h == "pause" for h in recent):
            return "stop"
        return "pause"
    return "continue"


def replacements_needed(trials: list[dict], events: list[dict], cfg: dict) -> int:
    """Number of the first `blocks.n` blocks invalidated by the outcome-blind rule."""
    from slc.capacity.analysis import e1r_validity, trial_summary

    by: dict[str, list[dict]] = {}
    for e in events:
        by.setdefault(e["trial_id"], []).append(e)
    bad = set()
    for t in trials:
        if t["block"] <= cfg["blocks"]["n"]:
            s = trial_summary(by.get(t["trial_id"], []), "treatment")
            if e1r_validity(s, t, cfg["validity"]):
                bad.add(t["block"])
    return min(len(bad), cfg["blocks"]["max_replacements"])


def next_fire(last_burst_end: float | None, *, min_gap_s: float, lead_s: float = 40.0, every_min: int = 2,
              now: float | None = None) -> float:
    """hh:mm:01 on a minute divisible by `every_min`, >= lead_s ahead and >= min_gap_s after the last burst."""
    now = time.time() if now is None else now
    earliest = max(now + lead_s, (last_burst_end or 0) + min_gap_s)
    t = math.floor(earliest / 60) * 60 + 1
    while t < earliest or (int(t // 60) % every_min):
        t += 60
    return float(t)


# ---------------------------------------------------------------------------
# AWS parts
# ---------------------------------------------------------------------------
def _jsonl_append(p: Path, rows: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, default=str) + "\n")


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.open(encoding="utf-8")] if p.exists() else []


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def preflight(camp: dict, session: int) -> dict:  # pragma: no cover - AWS
    """STS identity, region, applied quotas and 24 h account token usage. Writes preflight-<day>.json."""
    import boto3

    s = boto3.Session(profile_name=camp["identity"], region_name=camp["source_region"])
    ident = s.client("sts").get_caller_identity()
    sq = s.client("service-quotas")
    codes = {"tpm": "L-DC7FF66C", "rpm": "L-3F110E0F", "model_tokens_per_day": "L-D2912E70",
             "cross_model_tokens_per_day": "L-E3F10727"}
    applied = {k: sq.get_service_quota(ServiceCode="bedrock", QuotaCode=c)["Quota"]["Value"] for k, c in codes.items()}
    from slc.capacity.cw_reconcile import queries

    cw = s.client("cloudwatch")
    now = datetime.now(timezone.utc)
    r = cw.get_metric_data(MetricDataQueries=[q for q in queries(3600) if q["Label"] in ("account_InputTokenCount",
                                                                                      "account_OutputTokenCount")],
                           StartTime=datetime.fromtimestamp(now.timestamp() - 86400, timezone.utc), EndTime=now)
    used24 = sum(sum(x["Values"]) for x in r["MetricDataResults"])
    led = CampaignLedger(camp)
    led.state["totals"]["other_cost_usd"] += 2 * camp["cloudwatch_usd_per_metric"]
    sess_rows = [t for t in designs.e1r_schedule() if t["session"] == session and not t["replacement"]]
    est = len(sess_rows) * (1521 + 100) * (designs.INPUT_TOKENS + budget.OUTPUT_TOKENS)
    if session == 1:
        est += budget.e2_pilot(camp).tokens
    checks = {
        "account": ident["Account"] == camp["account"],
        "role": f":assumed-role/{camp.get('expected_role', 'ResearchAdmin')}/" in ident["Arn"],
        "region": s.region_name == camp["source_region"],
        "quotas_match": all(applied[k] == camp["applied_quotas"][k] for k in codes),
        "headroom": used24 + est <= camp["applied_quotas"]["cross_model_tokens_per_day"] - camp["safety"]["min_cross_model_headroom_tokens"],
        "session_within_day_cap": est <= camp["proposed_caps"]["tokens_per_utc_day"],
    }
    out = {"utc": now.isoformat(), "session": session, "arn": ident["Arn"], "applied_quotas": applied,
           "account_tokens_last_24h": used24, "session_estimate_tokens": est, "checks": checks, "ok": all(checks.values())}
    p = ROOT / camp["campaign"] / f"preflight-{_utc_day()}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str))
    led.note(kind="preflight", ok=out["ok"], session=session)
    return out


def _preflight_ok(camp: dict) -> dict:
    p = ROOT / camp["campaign"] / f"preflight-{_utc_day()}.json"
    if not p.exists():
        raise Blocked(f"no preflight for UTC day {_utc_day()}: run `python -m slc.capacity.runner preflight`")
    pf = json.loads(p.read_text())
    if not pf["ok"]:
        raise Blocked(f"preflight failed: {pf['checks']}")
    return pf


def _burst(camp: dict, jobs, fire_at: float):  # pragma: no cover - AWS
    from slc.reservation import mpdispatch as mpd

    infer = designs.load("capacity_e1r.yaml")["workload"]["inference"]
    return mpd.dispatch(jobs, region=camp["source_region"], profile=camp["identity"], model_id=camp["model_id"], infer=infer,
                        n_procs=min(8, max(1, math.ceil(len(jobs) / 125))), fire_at=fire_at, delay="during")


def run_e1r(camp: dict, session: int) -> dict:  # pragma: no cover - AWS
    from slc.capacity.analysis import trial_summary
    from slc.reservation import mpdispatch as mpd
    from slc.reservation.prompts import estimate_tokens, prompt_set

    require_approval(camp, "E1R")
    pf = _preflight_ok(camp)
    cfg = designs.load("capacity_e1r.yaml")
    d = ROOT / camp["campaign"] / "E1R"
    led = CampaignLedger(camp)
    done = {t["trial_id"] for t in _jsonl(d / "trials.jsonl")}
    sched = designs.e1r_schedule(cfg)
    todo = [t for t in sched if t["session"] == session and not t["replacement"]]
    if session == cfg["blocks"]["sessions"]:
        k = replacements_needed(_jsonl(d / "trials.jsonl"), _jsonl(d / "requests.jsonl"), cfg)
        rep_blocks = sorted({t["block"] for t in sched if t["replacement"]})[:k]
        todo += [t for t in sched if t["block"] in rep_blocks]
    prompt = prompt_set(1)[0]
    history: list[str] = []
    last_end = None
    other_today = pf["account_tokens_last_24h"]
    for t in todo:
        if t["trial_id"] in done:
            continue
        require_approval(designs.load("capacity_campaign.yaml"), "E1R")  # re-read: approval can be withdrawn mid-run
        n = t["n_treatment"] + t["n_sentinel"]
        est_tok = n * (designs.INPUT_TOKENS + budget.OUTPUT_TOKENS)
        probs = led.check(requests=2 * n, tokens=est_tok, cost=est_tok * 0.14 / 1e6, day=_utc_day(), other_usage_today=other_today)
        if probs:
            led.note(kind="stop", reason=probs, trial=t["trial_id"])
            raise Blocked(f"budget: {probs}")
        meta = {"trial_id": t["trial_id"], "block": t["block"], "session": t["session"], "arm": t["arm"],
                "planned_input_tokens": estimate_tokens(prompt), "experiment": "E1R"}
        jobs = [mpd.Job("conditioner", k, t["max_tokens"], prompt, meta) for k in range(t["n_treatment"])]
        jobs += [mpd.Job("probe", k, cfg["workload"]["sentinel_max_tokens"], prompt, meta) for k in range(t["n_sentinel"])]
        fire = next_fire(last_end, min_gap_s=camp["safety"]["min_gap_between_bursts_s"], every_min=cfg["workload"]["fire_every_min"])
        r = _burst(camp, jobs, fire)
        for e in r["events"]:
            e["role"] = {"conditioner": "treatment", "probe": "sentinel"}[e["role"]]
            e["t"] = e["start_ts"] - r["fire_at"]
            e["fire_at"] = r["fire_at"]
        last_end = max((e["end_ts"] for e in r["events"] if e.get("end_ts")), default=time.time())
        _jsonl_append(d / "requests.jsonl", r["events"])
        _jsonl_append(d / "warmup.jsonl", r["warmup"])
        led.record("E1R", r["events"] + r["warmup"], day=_utc_day())
        s = trial_summary(r["events"], "treatment")
        rec = {**t, "fire_at": r["fire_at"], "warm_at": r["warm_at"], "probe_release": r["probe_release"],
               "warmups_running_at_fire": sum(1 for w in r["warmup"] if (w.get("end_ts") or 0) > r["fire_at"]),
               "warmup_error_codes": sorted({w.get("error_code") for w in r["warmup"]} - {None}),
               "completed_utc": datetime.now(timezone.utc).isoformat(), "preflight_utc": pf["utc"]}
        _jsonl_append(d / "trials.jsonl", [rec])
        stop = hard_stop(r["events"] + r["warmup"])
        if stop:
            led.note(kind="stop", reason=stop, trial=t["trial_id"])
            raise Blocked(stop)
        act = safety_action(s, history, camp["safety"])
        history.append(act)
        print(f"[E1R] {t['trial_id']} 503={s['n_capacity_503']}/{s['n_offered']} transport={s['n_transport']} "
              f"429={s['n_throttle_429']} spread={s['dispatch_spread_s']:.2f}s action={act}", flush=True)
        if act == "stop":
            led.note(kind="stop", reason="safety rule", trial=t["trial_id"])
            raise Blocked("safety rule: stop")
        if act == "pause":
            led.note(kind="pause", trial=t["trial_id"])
            time.sleep(600)
    return {"session": session, "trials_done": len(_jsonl(d / "trials.jsonl"))}


def run_e2p(camp: dict) -> dict:  # pragma: no cover - AWS
    from slc.capacity.analysis import trial_summary
    from slc.reservation import mpdispatch as mpd
    from slc.reservation.prompts import estimate_tokens, prompt_set

    require_approval(camp, "E2P")
    pf = _preflight_ok(camp)
    cfg = designs.load("capacity_e2_pilot.yaml")
    d = ROOT / camp["campaign"] / "E2P"
    led = CampaignLedger(camp)
    done = {w["window_id"] for w in _jsonl(d / "windows.jsonl")}
    prompt = prompt_set(1)[0]
    last_end = None
    history: list[str] = []
    for w in designs.e2_schedule(cfg):
        if w["window_id"] in done:
            continue
        require_approval(designs.load("capacity_campaign.yaml"), "E2P")
        fg = cfg["foreground"]
        n_est = int(fg["rate_per_s"] * (fg["before_s"] + fg["after_s"])) + 2 * w["b_n"]
        est_tok = n_est * (designs.INPUT_TOKENS + budget.OUTPUT_TOKENS)
        probs = led.check(requests=n_est, tokens=est_tok, cost=est_tok * 0.14 / 1e6, day=_utc_day(),
                          other_usage_today=pf["account_tokens_last_24h"])
        if probs:
            raise Blocked(f"budget: {probs}")
        fire = next_fire(last_end, min_gap_s=cfg["cooldown_s"], lead_s=fg["before_s"] + 40, every_min=2)
        a_out = d / "foreground.jsonl"
        # Application A: separate OS process, own boto3 session; it receives only its own schedule.
        a = subprocess.Popen([sys.executable, "-m", "slc.capacity.e2clients", "foreground", "--window-id", w["window_id"],
                              "--start", str(fire - fg["before_s"]), "--end", str(fire + fg["after_s"]),
                              "--rate", str(fg["rate_per_s"]), "--max-tokens", str(fg["max_tokens"]),
                              "--max-in-flight", str(fg["max_in_flight"]), "--out", str(a_out)])
        b_events = []
        if w["b_n"]:
            meta = {"window_id": w["window_id"], "condition": w["condition"], "planned_input_tokens": estimate_tokens(prompt),
                    "experiment": "E2P"}
            jobs = [mpd.Job("conditioner", k, w["b_max_tokens"], prompt, meta) for k in range(w["b_n"])]
            r = _burst(camp, jobs, fire)
            for e in r["events"]:
                e["role"] = "background"
            b_events = r["events"]
            _jsonl_append(d / "background.jsonl", b_events)
            _jsonl_append(d / "background_warmup.jsonl", r["warmup"])
            led.record("E2P_B", b_events + r["warmup"], day=_utc_day())
        a.wait(timeout=fg["before_s"] + fg["after_s"] + 600)
        a_events = [e for e in _jsonl(a_out) if e.get("window_id") == w["window_id"]]
        led.record("E2P_A", a_events, day=_utc_day())
        _jsonl_append(d / "windows.jsonl", [{**w, "fire_at": fire, "a_exit": a.returncode, "completed_utc": datetime.now(timezone.utc).isoformat()}])
        last_end = time.time()
        stop = hard_stop(a_events + b_events)
        if stop:
            raise Blocked(stop)
        s = trial_summary(b_events, "background") if b_events else {}
        act = safety_action(s, history, camp["safety"])
        history.append(act)
        print(f"[E2P] {w['window_id']} A={len(a_events)} B503={s.get('n_capacity_503')} action={act}", flush=True)
        if act == "stop":
            raise Blocked("safety rule: stop")
        if act == "pause":
            time.sleep(600)
    return {"windows_done": len(_jsonl(d / "windows.jsonl"))}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["preflight", "e1r", "e2p", "status"])
    ap.add_argument("--session", type=int, default=1)
    a = ap.parse_args(argv)
    camp = designs.load("capacity_campaign.yaml")
    try:
        if a.cmd == "status":
            print(json.dumps({"approval_problems": {e: approval_problems(camp, e) for e in ("E1R", "E2P")},
                              "ledger": CampaignLedger(camp).state["totals"]}, indent=1))
            return 0
        if a.cmd == "preflight":
            print(json.dumps(preflight(camp, a.session), indent=1, default=str))
            return 0
        res = run_e1r(camp, a.session) if a.cmd == "e1r" else run_e2p(camp)
        print(json.dumps(res, indent=1))
        return 0
    except Blocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
