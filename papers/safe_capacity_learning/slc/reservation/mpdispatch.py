"""Multi-process burst dispatcher with pre-opened connections (2026-12-05 deviation).

Why: S3 measured the single-process threaded dispatcher at 5.3 s spread for
1,000 requests (TLS handshakes during the burst plus SigV4 signing serialised
by the GIL). E1-L needs ~1,000-2,500 requests in flight together.

How:
- `n_procs` worker processes, each with its own boto3 client and one thread
  per request, so signing runs on several cores;
- at `warm_at` every thread sends one request with maxTokens = 10,001. Bedrock
  rejects it with ValidationException before inference (S2: 0 tokens), which
  opens and keeps a TLS connection in the pool;
- conditioners fire at the shared wall-clock `fire_at`;
- probes wait on a cross-process Event the parent sets ("during": once every
  conditioner has started; otherwise `delay` seconds after every conditioner
  has finished), exactly as e1l.run_trial does in one process.

Events use the e1l/S3 schema, so trial_metrics and burst_stats apply as-is.
Warm-up calls are returned separately (role "warmup") and counted as requests.
"""

from __future__ import annotations

import multiprocessing as mp
import threading
import time
from dataclasses import dataclass

WARM_MAX_TOKENS = 10_001  # rejected before inference (S2 V1 validation)
WARM_STAGGER_S = 15.0     # warm-ups spread over [warm_at - 15 s, warm_at]


@dataclass(frozen=True)
class Job:
    role: str           # "conditioner" | "probe" | "capability"
    seq: int
    max_tokens: int
    prompt: str
    meta: dict


def split(jobs: list[Job], n_procs: int) -> list[list[Job]]:
    """Round-robin, so every process holds a similar mix of roles."""
    parts: list[list[Job]] = [[] for _ in range(max(1, n_procs))]
    for i, j in enumerate(jobs):
        parts[i % len(parts)].append(j)
    return [p for p in parts if p]


def _worker(jobs, cfg, warm_at, fire_at, probe_go, cond_started, cond_done, q):  # pragma: no cover - AWS
    import resource

    from slc.reservation.client import invoke_stream, make_bedrock_client

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(max(soft, 4 * len(jobs) + 256), hard), hard))
    c = make_bedrock_client(cfg["region"], max_workers=len(jobs) + 8, connect_timeout_s=10, read_timeout_s=180,
                            profile=cfg["profile"])
    out, warm, lock = [], [], threading.Lock()

    # 2026-12-05 08:55 EST: stagger warm-ups over WARM_STAGGER_S before warm_at (formal trial
    # formal-r1-during-M_hi: 1,621 simultaneous handshakes -> 383 connect errors, 55 warm-ups
    # still running at fire time, spread 5.24 s). Only connection timing changes.
    order = {id(j): i for i, j in enumerate(jobs)}

    def run(j: Job) -> None:
        offset = WARM_STAGGER_S * (1.0 - order[id(j)] / max(1, len(jobs)))
        time.sleep(max(0.0, warm_at - offset - time.time()))
        if cfg["warm"]:
            w = invoke_stream(c, model_id=cfg["model_id"], prompt="ok", max_tokens=WARM_MAX_TOKENS, inference_config=cfg["infer"],
                              burndown_rate=1.0, meta={**j.meta, "role": "warmup", "seq": j.seq, "scheduled_t": 0.0,
                                                       "planned_input_tokens": 1})
            with lock:
                warm.append(w)
        if j.role == "probe":
            probe_go.wait(timeout=900)
        else:
            time.sleep(max(0.0, fire_at - time.time()))
            if j.role == "conditioner":
                with cond_started.get_lock():
                    cond_started.value += 1
        ev = invoke_stream(c, model_id=cfg["model_id"], prompt=j.prompt, max_tokens=j.max_tokens, inference_config=cfg["infer"],
                           burndown_rate=1.0, meta={**j.meta, "role": j.role, "seq": j.seq, "scheduled_t": 0.0, "proc": cfg.get("proc"),
                                                    "planned_input_tokens": j.meta.get("planned_input_tokens")})
        if j.role == "conditioner":
            with cond_done.get_lock():
                cond_done.value += 1
        with lock:
            out.append(ev)

    ths = [threading.Thread(target=run, args=(j,), daemon=True) for j in jobs]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=1200)
    q.put((out, warm))


def dispatch(jobs: list[Job], *, region: str, profile: str | None, model_id: str, infer: dict, n_procs: int = 8,
             warm: bool = True, warm_lead_s: float = 20.0, fire_at: float | None = None, delay: object = "during",
             during_wait_s: float = 5.0) -> dict:  # pragma: no cover - AWS
    """Run one coordinated burst. Returns events, warm-up events and timing."""
    ctx = mp.get_context("spawn")
    probe_go = ctx.Event()
    cond_started, cond_done = ctx.Value("i", 0), ctx.Value("i", 0)
    q = ctx.Queue()
    n_cond = sum(1 for j in jobs if j.role == "conditioner")
    n_probe = sum(1 for j in jobs if j.role == "probe")
    fire_at = fire_at or (time.time() + warm_lead_s + 15.0)
    warm_at = fire_at - warm_lead_s
    cfg = {"region": region, "profile": profile, "model_id": model_id, "infer": infer, "warm": warm}
    # "proc" (worker-process index = its own boto3 client and connection pool) is recorded on every
    # event since the capacity phase: the P0 audit found 503s clustered by worker process.
    procs = [ctx.Process(target=_worker, args=(p, {**cfg, "proc": i}, warm_at, fire_at, probe_go, cond_started, cond_done, q),
                         daemon=True) for i, p in enumerate(split(jobs, n_procs))]
    for p in procs:
        p.start()
    probe_release = None
    if n_probe:
        time.sleep(max(0.0, fire_at - time.time()))
        if delay == "during":
            deadline = time.time() + during_wait_s
            while cond_started.value < n_cond and time.time() < deadline:
                time.sleep(0.002)
        else:
            while cond_done.value < n_cond and time.time() < fire_at + 900:
                time.sleep(0.01)
            time.sleep(float(delay))
        probe_release = time.time()
        probe_go.set()
    events, warm_events = [], []
    for _ in procs:
        e, w = q.get(timeout=1500)
        events += e
        warm_events += w
    for p in procs:
        p.join(timeout=30)
    return {"events": events, "warmup": warm_events, "fire_at": fire_at, "warm_at": warm_at, "probe_release": probe_release}
