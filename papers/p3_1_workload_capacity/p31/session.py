"""Multi-process open-loop executor for one sweep step or one campaign session.

    python -m p31.session --spec SPEC.json --out PREFIX               (parent; started by p31.runner)
    python -m p31.session --spec SPEC.json --out PREFIX --worker K    (dispatch process K; started by the parent)

The schedule rows (deterministic offsets from the unit start S) are split round-robin over K dispatch processes.
Each process has its own boto3 client and thread pool and reuses the P3.0 Dispatcher unchanged:
bounded concurrency (a request that would exceed the cap is recorded as cap_skipped and never sent), no retries,
per-phase abort above 20% 429/503 in the last 30 s, hard stop on daily-quota or credential errors. Each process
does its own zero-token warm-up at S - 30 s and samples its CPU every second.

Outputs: PREFIX.requests.jsonl (all processes, with `worker`), PREFIX.samples.jsonl, PREFIX.meta.json.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from p31 import paths
from p31.workload import corpus, split_rows

PROFILE_FIELDS = ("stop_reason", "phase_abort", "n_sent", "n_cap_skipped", "dispatcher_start_late_s", "drain_incomplete")


def merge(prefix: Path, k: int) -> dict:
    """Merge the K worker outputs (pure file work; tested)."""
    events, samples, metas = [], [], []
    for i in range(k):
        wp = Path(f"{prefix}.w{i}")
        mp = Path(f"{wp}.meta.json")
        if not mp.exists():
            metas.append({"worker": i, "crashed": True})
            continue
        metas.append(json.loads(mp.read_text()))
        events += [json.loads(x) for x in open(f"{wp}.requests.jsonl", encoding="utf-8")]
        samples += [json.loads(x) for x in open(f"{wp}.samples.jsonl", encoding="utf-8")]
    events.sort(key=lambda e: (e.get("scheduled_ts") or 0, e.get("worker", 0)))
    with open(f"{prefix}.requests.jsonl", "w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, default=str) + "\n")
    with open(f"{prefix}.samples.jsonl", "w", encoding="utf-8") as fh:
        for s in sorted(samples, key=lambda s: (s["ts"], s.get("worker", 0))):
            fh.write(json.dumps(s) + "\n")
    stop = next((m.get("stop_reason") for m in metas if m.get("stop_reason")), None)
    aborts = {}
    for m in metas:
        aborts.update(m.get("phase_abort") or {})
    meta = {"workers": metas, "crashed": any(m.get("crashed") for m in metas), "stop_reason": stop, "phase_abort": aborts,
            "n_sent": sum(m.get("n_sent") or 0 for m in metas), "n_events": len(events),
            "n_cap_skipped": sum(1 for e in events if e.get("cap_skipped")),
            "dispatcher_start_late_s": max((m.get("dispatcher_start_late_s") or 0 for m in metas), default=None),
            "drain_incomplete": sum(m.get("drain_incomplete") or 0 for m in metas)}
    Path(f"{prefix}.meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return meta


def run_unit(spec: dict, prefix: Path) -> dict:  # pragma: no cover - AWS
    """Parent: write one spec per worker, start the workers, wait, merge."""
    cfg = spec["cfg"]
    k = cfg["client"]["worker_processes"]
    prefix.parent.mkdir(parents=True, exist_ok=True)
    if list(prefix.parent.glob(prefix.name + ".*")):                       # raw data are never overwritten
        raise FileExistsError(f"raw files already exist for {prefix}; move them aside (deviation log) before re-running")
    procs = []
    for i, rows in enumerate(split_rows(spec["rows"], k)):
        sp = Path(f"{prefix}.w{i}.spec.json")
        sp.write_text(json.dumps({**spec, "rows": rows, "worker": i}))
        procs.append(subprocess.Popen([sys.executable, "-m", "p31.session", "--spec", str(sp), "--out", f"{prefix}.w{i}",
                                       "--worker", str(i)], cwd=paths.STUDY_DIR))
    for p in procs:
        p.wait()
    meta = merge(prefix, k)
    meta.update({"unit": spec.get("unit"), "start_ts": spec["start_ts"], "end_ts": time.time(),
                 "start_utc": datetime.fromtimestamp(spec["start_ts"], timezone.utc).isoformat(),
                 "returncodes": [p.returncode for p in procs]})
    Path(f"{prefix}.meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return meta


def run_worker(spec: dict, prefix: Path) -> dict:  # pragma: no cover - AWS
    from p3.window import Dispatcher, net_bytes, tpot_ms
    from slc.capacity.realistic import _ConnCounter, open_fds, rss_mb, tcp_established
    from slc.reservation.client import invoke_stream, make_bedrock_client

    cfg, wid = spec["cfg"], spec["worker"]
    cl = cfg["client"]
    counter = _ConnCounter()
    lg = logging.getLogger("urllib3.connectionpool")
    lg.setLevel(logging.DEBUG)
    lg.addHandler(counter)
    lg.propagate = False
    client = make_bedrock_client(cfg["source_region"], max_workers=cl["max_in_flight_per_worker"] + 4,
                                 connect_timeout_s=cl["connect_timeout_s"], read_timeout_s=cl["read_timeout_s"],
                                 profile=cfg.get("identity") or None)
    prompts = {w: corpus(cfg, w) for w in {r["workload"] for r in spec["rows"]}}
    S = float(spec["start_ts"])
    meta = {"worker": wid, "pid": os.getpid(), "warmup": []}
    while time.time() < S - cl["warmup_lead_s"]:
        time.sleep(min(1.0, max(0.0, S - cl["warmup_lead_s"] - time.time())))
    for _ in range(cl["warmup_calls_per_worker"]):
        ev = invoke_stream(client, model_id=cfg["model_id"], prompt="warm-up", max_tokens=10001,
                           inference_config={"temperature": 0.0}, burndown_rate=1.0, meta={"phase": "warmup"})
        meta["warmup"].append({k: ev.get(k) for k in ("error_code", "http_status", "e2e_ms", "aws_request_id")})

    def invoke(r: dict, target: float, inf: int) -> None:
        w = cfg["workloads"][r["workload"]]
        ev = invoke_stream(client, model_id=cfg["model_id"], prompt=prompts[r["workload"]][r["prompt_index"]],
                           max_tokens=w["max_tokens"], inference_config={"temperature": cfg["common"]["temperature"],
                                                                         "topP": cfg["common"]["top_p"]},
                           burndown_rate=1.0,
                           meta={"unit": spec.get("unit"), "workload": r["workload"], "phase": r["phase"], "seq": r["seq"],
                                 "prompt_index": r["prompt_index"], "scheduled_ts": target, "t": r["t"], "rate": r["rate"],
                                 "in_flight_at_start": inf, "worker": wid})
        ev["dispatch_lag_ms"] = (ev["start_ts"] - target) * 1000
        ev["tpot_ms"] = tpot_ms(ev)
        ev["timeout"] = "timeout" in (ev.get("error_code") or "").lower() or "timed out" in (ev.get("error_message") or "").lower()
        D.finish(ev)

    D = Dispatcher(invoke, max_in_flight=cl["max_in_flight_per_worker"], abort_share=cfg["safety"]["abort_phase_if_429_503_share_over"])
    done = threading.Event()
    samples: list[dict] = []

    def sampler() -> None:
        last, lt, ln = os.times(), time.time(), net_bytes()
        while not done.is_set():
            time.sleep(1.0)
            now, nt, nn = os.times(), time.time(), net_bytes()
            samples.append({"ts": nt, "worker": wid, "in_flight": D.in_flight,
                            "cpu_cores": (now.user - last.user + now.system - last.system) / (nt - lt),
                            "loadavg1": os.getloadavg()[0], "rss_mb": rss_mb(), "fds": open_fds(), "tcp443": tcp_established(),
                            "new_conns": counter.new, "dropped_conns": counter.dropped,
                            "net_rx_Bps": (nn[0] - ln[0]) / (nt - lt) if nn and ln else None})
            last, lt, ln = now, nt, nn

    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    meta["dispatcher_start_late_s"] = time.time() - S
    with ThreadPoolExecutor(max_workers=cl["max_in_flight_per_worker"]) as ex:
        meta["n_sent"] = D.run(spec["rows"], S, ex)
        deadline = time.time() + spec.get("drain_max_s", 120)
        while D.in_flight and time.time() < deadline:
            time.sleep(0.5)
        meta["drain_incomplete"] = D.in_flight
        ex.shutdown(wait=False, cancel_futures=True)
    done.set()
    th.join()
    with D.lock:
        events = list(D.events)
    for e in events:
        e.setdefault("worker", wid)
    meta.update({"n_events": len(events), "n_cap_skipped": sum(1 for e in events if e.get("cap_skipped")),
                 "stop_reason": D.stop_reason, "phase_abort": D.phase_abort, "end_ts": time.time()})
    with open(f"{prefix}.requests.jsonl", "w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, default=str) + "\n")
    with open(f"{prefix}.samples.jsonl", "w", encoding="utf-8") as fh:
        for s in samples:
            fh.write(json.dumps(s) + "\n")
    Path(f"{prefix}.meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return meta


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--worker", type=int)
    a = ap.parse_args(argv)
    spec = json.loads(a.spec.read_text())
    (run_worker if a.worker is not None else run_unit)(spec, a.out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
