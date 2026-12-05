"""Capacity phase 2: realistic gateway workloads from an EC2 client (docs/REVISED_EXPERIMENT_PROTOCOL.md).

    python -m slc.capacity.realistic preflight --stage C      # STS, Service Quotas, CloudWatch 24 h usage, clock
    python -m slc.capacity.realistic smoke                    # 30 requests, connectivity + instrumentation
    python -m slc.capacity.realistic calib                    # C: 1 -> 16 RPS ladder with gates
    python -m slc.capacity.realistic shapes                   # D: W1-W6 at matched mean demand
    python -m slc.capacity.realistic tokens                   # E: max_tokens 128 / 4096 / 10000, paired blocks
    python -m slc.capacity.realistic xclient                  # F: independent foreground A + background B
    python -m slc.capacity.realistic status
    python -m slc.capacity.realistic client --spec S.json --out PREFIX   # one open-loop client process (internal)

Every billable stage needs experiments/configs/capacity_phase2.yaml approval
(approved, approved_by, approved_utc, stage in scope), a passing preflight for
the stage on the same UTC day, and ledger headroom; the approval file is
re-read before every window. The old 1,521-request burst campaign
(capacity-phase-1) is never resumed by this module.

Open loop: request k is sent at t0 + t_k whatever happened before. No retries
(SDK retries are off). A window stops dispatching early only on a hard stop
(daily quota, credentials) or on provider overload (> overload_share of the
requests finished in the last 30 s were 429/503).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import resource
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from slc.capacity import designs
from slc.capacity.runner import Blocked, CampaignLedger, approval_problems, hard_stop
from slc.paths import RUNS_DIR
from slc.reservation.prompts import TOPICS, _SENTENCE, build_prompt, estimate_tokens

ROOT = RUNS_DIR / "capacity"
CONFIG = "capacity_phase2.yaml"
STAGES = ("C", "D", "E", "F")

# ---------------------------------------------------------------------------
# Prompts. Short = the phase-1 prompt family (384 input tokens, ~101 output tokens),
# rotated over 16 topics. Long = same family, ~1,900 input tokens, ~40 points (~500 output tokens).
# ---------------------------------------------------------------------------
_LONG_INSTRUCTION = (
    "Using only the notes above, write exactly 40 numbered points about {topic}. "
    "Each point must be one sentence of 8 to 10 words. "
    "Do not add a title, introduction, or conclusion."
)
N_PROMPTS = len(TOPICS)


def short_prompt(i: int) -> str:
    return build_prompt(i % N_PROMPTS)


def long_prompt(i: int, *, padding_sentences: int = 45) -> str:
    topic = TOPICS[i % N_PROMPTS]
    body = " ".join(_SENTENCE.format(i=k + 1, topic=topic) for k in range(padding_sentences))
    return f"{body}\n\n{_LONG_INSTRUCTION.format(topic=topic)}"


EST_TOKENS = {"short": 384 + 104, "long": 1900 + 520}   # planning only; the ledger records measured usage


# ---------------------------------------------------------------------------
# Arrival processes (pure, seeded, tested)
# ---------------------------------------------------------------------------
def _poisson(rng: np.random.Generator, rate: float, dur: float) -> np.ndarray:
    if rate <= 0:
        return np.zeros(0)
    n = rng.poisson(rate * dur)
    return np.sort(rng.uniform(0.0, dur, n))


def arrival_times(spec: dict, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """-> (times in [0, duration), is_long flags). Shapes: steady, poisson, bursts, sinusoid, mixed, token_bursts, segments."""
    shape, dur = spec["shape"], float(spec["duration_s"])
    rate = float(spec.get("rate", 0.0))
    if shape == "steady":
        t = np.arange(0.0, dur, 1.0 / rate) if rate > 0 else np.zeros(0)
        return t, np.zeros(len(t), bool)
    if shape == "poisson":
        t = _poisson(rng, rate, dur)
        return t, np.zeros(len(t), bool)
    if shape == "bursts":
        B, every, span = int(spec["burst_size"]), float(spec["burst_every_s"]), float(spec["burst_span_s"])
        base = rate - B / every
        if base < 0:
            raise ValueError("burst_size / burst_every_s exceeds the mean rate")
        starts = np.arange(float(spec.get("burst_offset_s", every / 2)), dur, every)
        bt = np.concatenate([s + rng.uniform(0.0, span, B) for s in starts]) if len(starts) else np.zeros(0)
        t = np.sort(np.concatenate([_poisson(rng, base, dur), bt[bt < dur]]))
        return t, np.zeros(len(t), bool)
    if shape == "sinusoid":
        amp, period = float(spec["amplitude"]), float(spec["period_s"])
        lam_max = rate * (1 + amp)
        cand = _poisson(rng, lam_max, dur)
        keep = rng.uniform(0, 1, len(cand)) < rate * (1 + amp * np.sin(2 * np.pi * cand / period)) / lam_max
        t = cand[keep]
        return t, np.zeros(len(t), bool)
    if shape == "mixed":
        t = _poisson(rng, rate, dur)
        return t, rng.uniform(0, 1, len(t)) < float(spec["p_long"])
    if shape == "token_bursts":
        t = np.arange(0.0, dur, 1.0 / rate)
        every, span = float(spec["long_every_s"]), float(spec["long_span_s"])
        return t, ((t - float(spec.get("long_offset_s", 0.0))) % every) < span
    if shape == "segments":   # piecewise-constant Poisson: [[seconds, rate, max_tokens], ...] (cycled)
        ts, mts, t0 = [], [], 0.0
        segs = spec["segments"]
        k = 0
        while t0 < dur:
            sec, r, mt = segs[k % len(segs)]
            sec = min(float(sec), dur - t0)
            x = t0 + _poisson(rng, float(r), sec)
            ts.append(x)
            mts.append(np.full(len(x), int(mt)))
            t0 += sec
            k += 1
        spec["_segment_max_tokens"] = np.concatenate(mts) if mts else np.zeros(0, int)
        t = np.concatenate(ts) if ts else np.zeros(0)
        return t, np.zeros(len(t), bool)
    raise ValueError(f"unknown shape {shape}")


def schedule(spec: dict) -> list[dict]:
    """Deterministic request list for one client window: seq, t (s from t0), kind, max_tokens, prompt_index."""
    spec = dict(spec)
    rng = np.random.default_rng(int(spec["seed"]))
    t, is_long = arrival_times(spec, rng)
    seg_mt = spec.get("_segment_max_tokens")
    out = []
    for k, (x, lg) in enumerate(zip(t.tolist(), is_long.tolist())):
        mt = int(seg_mt[k]) if seg_mt is not None else int(spec["long_max_tokens"] if lg else spec["max_tokens"])
        out.append({"seq": k, "t": round(float(x), 6), "kind": "long" if lg else "short", "max_tokens": mt,
                    "prompt_index": k % N_PROMPTS})
    return out


def estimate_window(spec: dict) -> dict:
    rows = schedule(spec)
    tok = sum(EST_TOKENS[r["kind"]] for r in rows)
    return {"requests": len(rows), "tokens": tok}


# ---------------------------------------------------------------------------
# Host instrumentation (Linux /proc; None elsewhere)
# ---------------------------------------------------------------------------
def tcp_established(port: int = 443) -> int | None:
    n, seen = 0, False
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(f).read_text().splitlines()[1:]
        except OSError:
            continue
        seen = True
        for ln in lines:
            p = ln.split()
            if len(p) > 3 and p[3] == "01" and p[2].rsplit(":", 1)[-1] == f"{port:04X}":
                n += 1
    return n if seen else None


def open_fds() -> int | None:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def rss_mb() -> float:
    try:
        for ln in Path("/proc/self/status").read_text().splitlines():
            if ln.startswith("VmRSS:"):
                return int(ln.split()[1]) / 1024
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)


class _ConnCounter(logging.Handler):
    """Counts new HTTPS connections opened by urllib3 (botocore's HTTP layer)."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.new = 0
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        m = record.getMessage()
        if m.startswith("Starting new HTTPS connection"):
            self.new += 1
        elif m.startswith("Resetting dropped connection"):
            self.dropped += 1


# ---------------------------------------------------------------------------
# One open-loop client window (runs in its own OS process)
# ---------------------------------------------------------------------------
def run_client(spec: dict, out_prefix: Path) -> dict:  # pragma: no cover - AWS
    from slc.reservation.client import invoke_stream, make_bedrock_client

    rows = schedule(spec)
    counter = _ConnCounter()
    lg = logging.getLogger("urllib3.connectionpool")
    lg.setLevel(logging.DEBUG)
    lg.addHandler(counter)
    lg.propagate = False
    pool = int(spec.get("max_in_flight", 512))
    c = make_bedrock_client(spec["region"], max_workers=pool, connect_timeout_s=10, read_timeout_s=120,
                            profile=spec.get("profile"))
    prompts = {("short", i): short_prompt(i) for i in range(N_PROMPTS)}
    prompts.update({("long", i): long_prompt(i) for i in range(N_PROMPTS)})
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    fh = open(f"{out_prefix}.requests.jsonl", "a", encoding="utf-8")
    lock = threading.Lock()
    state = {"in_flight": 0, "stop": None, "dispatched": 0}
    recent: deque = deque()
    overload_share = float(spec.get("overload_share", 0.05))
    t0 = float(spec["t0"])
    meta_base = {k: spec[k] for k in ("experiment", "stage", "window_id", "role", "condition", "block", "arm", "rep")
                 if k in spec}

    def work(r: dict, target: float) -> None:
        with lock:
            state["in_flight"] += 1
            inf = state["in_flight"]
        p = prompts[(r["kind"], r["prompt_index"])]
        ev = invoke_stream(c, model_id=spec["model_id"], prompt=p, max_tokens=r["max_tokens"],
                           inference_config={"temperature": 0.0, "topP": 1.0}, burndown_rate=1.0,
                           meta={**meta_base, "seq": r["seq"], "kind": r["kind"], "prompt_index": r["prompt_index"],
                                 "scheduled_ts": target, "t": r["t"], "in_flight_at_start": inf,
                                 "planned_input_tokens": estimate_tokens(p)})
        ev["dispatch_lateness_s"] = ev["start_ts"] - target
        with lock:
            state["in_flight"] -= 1
            fh.write(json.dumps(ev, default=str) + "\n")
            bad = ev.get("http_status") in (429, 503)
            now = time.time()
            recent.append((now, bad))
            while recent and recent[0][0] < now - 30:
                recent.popleft()
            hs = hard_stop([ev])
            if hs and not state["stop"]:
                state["stop"] = hs
            elif len(recent) >= 20 and sum(b for _, b in recent) / len(recent) > overload_share and not state["stop"]:
                state["stop"] = f"overload: >{overload_share:.0%} 429/503 in last 30 s"

    samples = open(f"{out_prefix}.samples.jsonl", "a", encoding="utf-8")
    done = threading.Event()

    def sampler() -> None:
        last = os.times()
        last_t = time.time()
        while not done.is_set():
            time.sleep(0.5)
            now_t, now = time.time(), os.times()
            cpu = (now.user - last.user + now.system - last.system) / max(1e-9, now_t - last_t)
            samples.write(json.dumps({"ts": now_t, "in_flight": state["in_flight"], "tcp443": tcp_established(),
                                      "cpu_cores": cpu, "rss_mb": rss_mb(), "fds": open_fds(),
                                      "new_conns": counter.new, "dropped_conns": counter.dropped,
                                      "loadavg1": os.getloadavg()[0]}) + "\n")
            last, last_t = now, now_t
        samples.flush()

    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    cpu0 = os.times()
    with ThreadPoolExecutor(max_workers=pool) as ex:
        for r in rows:
            target = t0 + r["t"]
            while True:
                d = target - time.time()
                if d <= 0:
                    break
                time.sleep(d - 0.002 if d > 0.004 else 0)
            if state["stop"]:
                break
            ex.submit(work, r, target)
            state["dispatched"] += 1
    done.set()
    th.join()
    cpu1 = os.times()
    fh.close()
    samples.close()
    meta = {"spec": {k: v for k, v in spec.items() if not k.startswith("_")}, "n_scheduled": len(rows),
            "n_dispatched": state["dispatched"], "stopped": state["stop"], "end_ts": time.time(),
            "new_connections": counter.new, "dropped_connections": counter.dropped,
            "cpu_s": cpu1.user - cpu0.user + cpu1.system - cpu0.system, "pid": os.getpid()}
    Path(f"{out_prefix}.meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return meta


# ---------------------------------------------------------------------------
# Campaign: approval, ledger, preflight
# ---------------------------------------------------------------------------
def campaign() -> dict:
    return designs.load(CONFIG)


def require(camp: dict, stage: str) -> None:
    p = approval_problems(camp, stage)
    if p:
        raise Blocked("billable run refused: " + "; ".join(p) + f" (experiments/configs/{CONFIG})")


def ledger(camp: dict) -> CampaignLedger:
    led = CampaignLedger(camp, ROOT / camp["campaign"] / "ledger.json")
    if not led.path.exists():   # carry the phase-1 consumption into the shared ceilings
        co = camp["carryover"]
        led.state["totals"].update({"requests": co["requests"], "input_tokens": co["input_tokens"],
                                    "output_tokens": co["output_tokens"], "cost_usd": co["cost_usd"]})
        led.state["by_utc_day"].update(co["by_utc_day"])
        led.state["experiments"]["carryover:" + co["from_campaign"]] = dict(co)
        led.save()
    return led


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _session(camp: dict):  # pragma: no cover - AWS
    import boto3

    return boto3.Session(profile_name=camp.get("identity") or None, region_name=camp["source_region"])


def preflight(camp: dict, stage: str, est_tokens: int) -> dict:  # pragma: no cover - AWS
    from slc.capacity.cw_reconcile import queries

    s = _session(camp)
    ident = s.client("sts").get_caller_identity()
    sq = s.client("service-quotas")
    codes = {"tpm": "L-DC7FF66C", "rpm": "L-3F110E0F", "model_tokens_per_day": "L-D2912E70",
             "cross_model_tokens_per_day": "L-E3F10727"}
    applied = {k: sq.get_service_quota(ServiceCode="bedrock", QuotaCode=c)["Quota"]["Value"] for k, c in codes.items()}
    cw = s.client("cloudwatch")
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    labs = ("account_InputTokenCount", "account_OutputTokenCount")
    r = cw.get_metric_data(MetricDataQueries=[q for q in queries(300) if q["Label"] in labs],
                           StartTime=datetime.fromtimestamp(now.timestamp() - 86400, timezone.utc), EndTime=now)
    used24 = sum(sum(x["Values"]) for x in r["MetricDataResults"])
    used_today = sum(v for x in r["MetricDataResults"] for ts, v in zip(x["Timestamps"], x["Values"]) if ts >= midnight)
    led = ledger(camp)
    led.state["totals"]["other_cost_usd"] += 2 * camp["cloudwatch_usd_per_metric"]   # 2 metrics requested
    q = camp["applied_quotas"]
    caps = camp["proposed_caps"]
    clock = subprocess.run(["chronyc", "tracking"], capture_output=True, text=True).stdout if Path("/usr/bin/chronyc").exists() else ""
    checks = {
        "account": ident["Account"] == camp["account"],
        "role": f":assumed-role/{camp['expected_role']}/" in ident["Arn"],
        "region": s.region_name == camp["source_region"],
        "quotas_match": all(applied[k] == q[k] for k in codes),
        # conservative: treat the cross-model daily quota as a rolling 24 h window
        "headroom": used24 + est_tokens <= q["cross_model_tokens_per_day"] - camp["safety"]["min_cross_model_headroom_tokens"],
        "stage_within_day_cap": led.day_tokens(_utc_day()) + est_tokens <= caps["tokens_per_utc_day"],
        "stage_within_campaign_caps": not [x for x in led.check(requests=0, tokens=est_tokens, cost=est_tokens * 0.14 / 1e6,
                                                                 day=_utc_day(), other_usage_today=0)
                                           if x != "cross-model daily quota headroom"],
    }
    out = {"utc": now.isoformat(), "stage": stage, "arn": ident["Arn"], "applied_quotas": applied,
           "account_tokens_last_24h": used24, "account_tokens_since_utc_midnight": used_today,
           "stage_estimate_tokens": est_tokens, "ledger_totals": led.state["totals"], "clock": clock[:600],
           "checks": checks, "ok": all(checks.values())}
    p = ROOT / camp["campaign"] / f"preflight-{stage}-{_utc_day()}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str))
    led.note(kind="preflight", stage=stage, ok=out["ok"], used24=used24, est=est_tokens)
    return out


# ---------------------------------------------------------------------------
# Window execution (parent process)
# ---------------------------------------------------------------------------
def _next_minute(lead_s: float = 15.0) -> float:
    t = time.time() + lead_s
    return math.floor(t / 60) * 60 + 60.0


def run_window(camp: dict, stage: str, window_id: str, client_specs: list[dict], out_dir: Path,
               t0: float | None = None) -> dict:  # pragma: no cover - AWS
    """Start one client process per spec (same t0), wait, record the ledger, return per-client results."""
    from slc.capacity.realistic_analysis import window_summary

    camp = campaign()                 # re-read: approval can be withdrawn at any time
    require(camp, stage)
    led = ledger(camp)
    est = [estimate_window(s) for s in client_specs]
    probs = led.check(requests=sum(e["requests"] for e in est), tokens=sum(e["tokens"] for e in est),
                      cost=sum(e["tokens"] for e in est) * 0.14 / 1e6, day=_utc_day(), other_usage_today=0)
    if probs:
        led.note(kind="stop", reason=probs, window=window_id)
        raise Blocked(f"ledger: {probs}")
    t0 = t0 or _next_minute()
    procs = []
    for s in client_specs:
        spec = {**s, "t0": t0, "window_id": window_id, "stage": stage, "region": camp["source_region"],
                "model_id": camp["model_id"], "profile": camp.get("identity") or None,
                "overload_share": camp["safety"]["overload_share"]}
        prefix = out_dir / f"{window_id}.{s['role']}"
        sp = Path(f"{prefix}.spec.json")
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(spec, indent=1))
        procs.append((s, prefix, subprocess.Popen([sys.executable, "-m", "slc.capacity.realistic", "client", "--spec", str(sp),
                                                    "--out", str(prefix)])))
    res = {}
    for s, prefix, p in procs:
        p.wait()
        meta = json.loads(Path(f"{prefix}.meta.json").read_text())
        events = [json.loads(x) for x in open(f"{prefix}.requests.jsonl", encoding="utf-8")]
        samples = [json.loads(x) for x in open(f"{prefix}.samples.jsonl", encoding="utf-8")]
        led.record(f"{stage}:{s['role']}", events, day=_utc_day())
        summ = window_summary(events, samples, meta, slo=camp["slo"])
        res[s["role"]] = summ
        with (out_dir / "windows.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"window_id": window_id, "stage": stage, "role": s["role"], "t0": t0,
                                 "completed_utc": datetime.now(timezone.utc).isoformat(),
                                 **{k: s.get(k) for k in ("condition", "block", "arm", "rep", "shape", "rate", "level")},
                                 "summary": summ}, default=str) + "\n")
    for s, _, _ in procs:
        r = res[s["role"]]
        print(f"[{stage}] {window_id}.{s['role']} offered={r['offered_rps']:.2f} achieved={r['achieved_rps']:.2f} "
              f"inflight_mean={r['in_flight_mean']:.1f} ttft_p50={r['ttft_ms']['p50']} p99={r['ttft_ms']['p99']} "
              f"503={r['n_503']} 429={r['n_429']} transport={r['n_transport']} lag_p99={r['lateness_ms']['p99']}ms "
              f"stopped={r['stopped']}", flush=True)
    stop = next((r["stopped"] for r in res.values() if r["stopped"]), None)
    if stop:
        led.note(kind="stop", reason=stop, window=window_id)
        raise Blocked(f"window {window_id} stopped: {stop}")
    return res


def wait_until(ts: float) -> None:  # pragma: no cover
    while time.time() < ts:
        time.sleep(min(1.0, ts - time.time()))


def gate(summary: dict, g: dict) -> list[str]:
    """Outcome-blind validity / advancement gate for one client window (pure; tested)."""
    out = []
    if summary["n_dispatched"] < summary["n_scheduled"]:
        out.append("not all scheduled requests dispatched")
    if (summary["transport_share"] or 0) > g["max_transport_share"]:
        out.append("transport errors")
    if summary["lateness_ms"]["p99"] is not None and summary["lateness_ms"]["p99"] > g["max_lateness_p99_ms"]:
        out.append("dispatch lateness")
    if summary["offered_rps"] and abs(summary["achieved_rps"] / summary["offered_rps"] - 1) > g["max_rate_error"]:
        out.append("achieved rate")
    if (summary.get("cpu_util") or 0) > g["max_cpu_util"]:
        out.append("client CPU")
    return out


def provider_ok(summary: dict, g: dict) -> list[str]:
    """Advancement condition on provider responses (calibration only; never used to invalidate E/F windows)."""
    out = []
    if (summary["throttle_share"] or 0) > g["max_429_share"]:
        out.append("429 share")
    if (summary["any_503_share"] or 0) > g["max_503_share"]:
        out.append("503 share")
    return out


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------
def stage_dir(camp: dict, stage: str) -> Path:
    return ROOT / camp["campaign"] / stage


def _done(d: Path) -> set[str]:
    p = d / "windows.jsonl"
    return {json.loads(x)["window_id"] for x in p.open()} if p.exists() else set()


def _preflight_ok(camp: dict, stage: str) -> dict:
    p = ROOT / camp["campaign"] / f"preflight-{stage}-{_utc_day()}.json"
    if not p.exists():
        raise Blocked(f"no preflight for stage {stage} on {_utc_day()}")
    pf = json.loads(p.read_text())
    if not pf["ok"]:
        raise Blocked(f"preflight failed: {pf['checks']}")
    return pf


def plan(camp: dict, stage: str, cal: dict | None = None) -> list[dict]:
    """Window list for a stage: [{window_id, clients: [spec...], ...}] (pure given cal; tested)."""
    P = camp["plan"]
    base = {"max_in_flight": 512}
    if stage == "S":
        return [{"window_id": "smoke", "clients": [{**base, "role": "client", "experiment": "smoke", "shape": "steady",
                                                    "rate": 0.5, "duration_s": 60, "max_tokens": 1024, "seed": 1}]}]
    if stage == "C":
        c = P["C"]
        return [{"window_id": f"C-{lv:g}rps", "level": lv,
                 "clients": [{**base, "role": "client", "experiment": "C", "shape": "poisson", "rate": lv,
                              "level": lv, "duration_s": c["duration_s"][str(lv)] if str(lv) in c["duration_s"] else c["duration_s"]["default"],
                              "max_tokens": c["max_tokens"], "seed": 1000 + int(lv * 10)}]} for lv in c["levels"]]
    op = cal["operating_rps"]
    if stage == "D":
        d = P["D"]
        mean = op * d["mean_fraction_of_operating"]
        B = cal["burst_size"]
        shapes = {
            "W1": {"shape": "steady"},
            "W2": {"shape": "poisson"},
            "W3": {"shape": "bursts", "burst_size": B, "burst_every_s": d["burst_every_s"], "burst_span_s": d["burst_span_s"]},
            "W4": {"shape": "mixed", "p_long": d["p_long"]},
            "W5": {"shape": "sinusoid", "amplitude": d["sin_amplitude"], "period_s": d["sin_period_s"]},
            "W6": {"shape": "token_bursts", "long_every_s": d["long_every_s"], "long_span_s": d["long_every_s"] * d["p_long"]},
        }
        rng = np.random.default_rng(d["seed"])
        out = []
        for rep in range(1, d["reps"] + 1):
            for w in rng.permutation(sorted(shapes)).tolist():
                out.append({"window_id": f"D-r{rep}-{w}", "shape_id": w, "rep": rep,
                            "clients": [{**base, "role": "client", "experiment": "D", "shape_id": w, "rep": rep, "rate": mean,
                                         "duration_s": d["duration_s"], "max_tokens": d["max_tokens"],
                                         "long_max_tokens": d["long_max_tokens"], "seed": d["seed"] * 100 + rep,
                                         **shapes[w]}]})
        return out
    if stage == "E":
        e = P["E"]
        rng = np.random.default_rng(e["seed"])
        out = []
        for b in range(1, e["blocks"] + 1):
            for arm in rng.permutation(sorted(e["arms"])).tolist():
                out.append({"window_id": f"E-b{b:02d}-{arm}", "block": b, "arm": arm,
                            "clients": [{**base, "role": "client", "experiment": "E", "block": b, "arm": arm,
                                         "shape": "poisson", "rate": op, "duration_s": e["duration_s"],
                                         "max_tokens": e["arms"][arm], "seed": e["seed"] * 1000 + b}]})
        return out
    if stage == "F":
        f = P["F"]
        rng = np.random.default_rng(f["seed"])
        out = []
        conds = sorted(f["background"])
        for rep in range(1, f["reps"] + 1):
            order = conds if rep == 1 else rng.permutation(conds).tolist()   # rep 1: increasing demand (safety ramp)
            for cnd in order:
                a = {**base, "role": "A", "experiment": "F", "condition": cnd, "rep": rep, "shape": "poisson",
                     "rate": f["foreground"]["rate"], "duration_s": f["duration_s"], "max_tokens": f["foreground"]["max_tokens"],
                     "seed": f["seed"] * 1000 + rep}           # same A schedule in every condition of a rep
                clients = [a]
                bg = f["background"][cnd]
                if bg:   # keep aggregate demand <= the calibrated operating level
                    bg = _scale_bg(bg, min(1.0, (op - f["foreground"]["rate"]) / f["max_background_rps"]))
                    clients.append({**base, "role": "B", "experiment": "F", "condition": cnd, "rep": rep,
                                    "duration_s": f["duration_s"], "seed": f["seed"] * 1000 + 500 + rep, **bg})
                out.append({"window_id": f"F-r{rep}-{cnd}", "condition": cnd, "rep": rep, "clients": clients})
        return out
    raise ValueError(stage)


def _scale_bg(bg: dict, k: float) -> dict:
    bg = dict(bg)
    if "rate" in bg:
        bg["rate"] = bg["rate"] * k
    if "segments" in bg:
        bg["segments"] = [[a, r * k, m] for a, r, m in bg["segments"]]
    return bg


def stage_estimate(camp: dict, stage: str, cal: dict | None) -> dict:
    ws = plan(camp, stage, cal)
    req = tok = 0
    for w in ws:
        for c in w["clients"]:
            e = estimate_window(c)
            req, tok = req + e["requests"], tok + e["tokens"]
    cyc = cycle_s(camp, stage)
    return {"windows": len(ws), "requests": req, "tokens": tok, "cost_usd": tok * 0.14 / 1e6 * 0.55,
            "minutes": len(ws) * cyc / 60}


def cycle_s(camp: dict, stage: str) -> int:
    return int((camp["plan"].get(stage) or {}).get("cycle_s", camp["plan"]["cycle_s"]))


def calibration_result(camp: dict) -> dict:
    p = stage_dir(camp, "C") / "calibration.json"
    if not p.exists():
        raise Blocked("stage C (calibration) has not produced calibration.json")
    return json.loads(p.read_text())


def run_stage(camp: dict, stage: str) -> dict:  # pragma: no cover - AWS
    require(camp, stage if stage != "S" else "C")
    cal = None if stage in ("S", "C") else calibration_result(camp)
    _preflight_ok(camp, "C" if stage == "S" else stage)
    d = stage_dir(camp, stage)
    done = _done(d)
    cw_stop = threading.Event()
    cw_th = None
    if stage in ("E", "F"):   # stage G: CloudWatch reporting-delay poller during the confirmatory stages
        cw_th = threading.Thread(target=cw_poll, args=(camp, d / "cloudwatch_poll.jsonl", cw_stop), daemon=True)
        cw_th.start()
    cyc = cycle_s(camp, stage)
    results = []
    try:
        for w in plan(camp, stage, cal):
            if w["window_id"] in done:
                continue
            t0 = _next_minute()
            while int(t0) % cyc:
                t0 += 60
            res = run_window(camp, stage if stage != "S" else "C", w["window_id"], w["clients"], d, t0=t0)
            results.append((w, res))
            if stage in ("S", "C"):
                g = camp["gates"]
                r = res["client"]
                why = gate(r, g) + provider_ok(r, g)
                with (d / "gates.jsonl").open("a") as fh:
                    fh.write(json.dumps({"window_id": w["window_id"], "level": w.get("level"), "failed": why}) + "\n")
                if why:
                    print(f"[{stage}] gate failed at {w['window_id']}: {why}; ladder stops", flush=True)
                    break
    finally:
        cw_stop.set()
        if cw_th:
            cw_th.join(timeout=60)
    if stage == "C":
        write_calibration(camp)
    return {"stage": stage, "windows_done": len(_done(d))}


def write_calibration(camp: dict) -> dict:
    """Operating level = highest ladder level whose window passed every gate (capped at the 16 RPS reference)."""
    d = stage_dir(camp, "C")
    gates = [json.loads(x) for x in (d / "gates.jsonl").open()] if (d / "gates.jsonl").exists() else []
    wins = {json.loads(x)["window_id"]: json.loads(x) for x in (d / "windows.jsonl").open()} if (d / "windows.jsonl").exists() else {}
    passed = []
    for g in gates:
        if g["failed"]:
            break
        passed.append(g)
    if not passed:
        raise Blocked("no calibration level passed")
    top = passed[-1]
    s = wins[top["window_id"]]["summary"]
    e2e95 = s["e2e_ms"]["p95"] / 1000
    burst = int(math.ceil(top["level"] * e2e95))
    D = camp["plan"]["D"]
    mean = top["level"] * D["mean_fraction_of_operating"]
    burst = max(2, min(burst, int(0.75 * mean * D["burst_every_s"])))
    out = {"operating_rps": top["level"], "levels_passed": [g["level"] for g in passed],
           "levels_failed": [g for g in gates if g["failed"]], "e2e_p95_s_at_operating": e2e95,
           "in_flight_mean_at_operating": s["in_flight_mean"], "burst_size": burst,
           "burst_rule": "ceil(operating_rps * e2e_p95 at operating level), capped at 75% of one burst period's mean arrivals",
           "written_utc": datetime.now(timezone.utc).isoformat()}
    (d / "calibration.json").write_text(json.dumps(out, indent=1))
    return out


def cw_poll(camp: dict, out: Path, stop: threading.Event, every_s: float = 15.0) -> None:  # pragma: no cover - AWS
    from slc.reservation.cloudwatch import _q

    s = _session(camp)
    cw = s.client("cloudwatch")
    dims = [{"Name": "ModelId", "Value": camp["model_id"]}]
    q = [_q(f"profile_{m}", m, dims, 60, "Sum") for m in ("Invocations", "InputTokenCount", "InvocationServerErrors")]
    q.append(_q("profile_EstimatedTPMQuotaUsage", "EstimatedTPMQuotaUsage", dims, 60, "Sum"))
    led = ledger(camp)
    n = 0
    while not stop.is_set():
        now = datetime.now(timezone.utc)
        try:
            r = cw.get_metric_data(MetricDataQueries=q, StartTime=datetime.fromtimestamp(now.timestamp() - 600, timezone.utc),
                                   EndTime=now, ScanBy="TimestampAscending")
            n += len(q)
            with out.open("a") as fh:
                for x in r["MetricDataResults"]:
                    for ts, v in zip(x["Timestamps"], x["Values"]):
                        fh.write(json.dumps({"label": x["Label"], "period_start": ts.isoformat(), "value": v,
                                             "fetched_at": now.isoformat()}) + "\n")
        except Exception as exc:  # noqa: BLE001 - the poller must never stop the experiment
            with out.open("a") as fh:
                fh.write(json.dumps({"error": str(exc)[:200], "fetched_at": now.isoformat()}) + "\n")
        stop.wait(every_s)
    led = ledger(camp)
    led.state["totals"]["other_cost_usd"] += n * camp["cloudwatch_usd_per_metric"]
    led.note(kind="cloudwatch_poll", metrics_requested=n)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["preflight", "smoke", "calib", "shapes", "tokens", "xclient", "status", "estimate", "client"])
    ap.add_argument("--stage", default="C")
    ap.add_argument("--spec", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "client":
        run_client(json.loads(a.spec.read_text()), a.out)
        return 0
    camp = campaign()
    st = {"smoke": "S", "calib": "C", "shapes": "D", "tokens": "E", "xclient": "F"}
    try:
        if a.cmd == "status":
            print(json.dumps({"approval": {s: approval_problems(camp, s) for s in STAGES}, "ledger": ledger(camp).state["totals"]},
                             indent=1))
            return 0
        if a.cmd == "estimate":
            cal = None if a.stage in ("S", "C") else calibration_result(camp)
            print(json.dumps(stage_estimate(camp, a.stage, cal), indent=1))
            return 0
        if a.cmd == "preflight":
            cal = None if a.stage in ("S", "C") else calibration_result(camp)
            est = stage_estimate(camp, a.stage, cal)["tokens"]
            if a.stage == "C":
                est += stage_estimate(camp, "S", None)["tokens"]
            out = preflight(camp, a.stage, est)
            print(json.dumps(out, indent=1, default=str))
            return 0 if out["ok"] else 2
        print(json.dumps(run_stage(camp, st[a.cmd]), indent=1))
        return 0
    except Blocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
