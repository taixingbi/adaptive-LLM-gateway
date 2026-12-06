"""One measurement window, run in its own OS process (fresh boto3 client = identical warm-up every window).

    python -m p3.window --spec SPEC.json --out PREFIX      (started by p3.runner; never on its own)

Timeline (S = scheduled window start, wall clock, UTC):
    S - 30 s   warm-up: 2 zero-token calls (maxTokens 10,001 -> ValidationException, nothing billed)
    S          baseline probe   0.2 RPS steady, 300 s
    S + 300 s  fixed-load phase 0.8 RPS steady, 300 s (rate frozen by calibration)
    then       drain in-flight requests (<= 120 s), write PREFIX.requests.jsonl / .samples.jsonl / .meta.json

Open loop, no retries. A request whose dispatch would exceed max_in_flight is NOT sent and is recorded
with cap_skipped=True. Within a phase, dispatch stops if > abort share of the requests finished in the
last 30 s were 429/503 (>= 10 finished), or on a hard stop (daily quota, credentials).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from p3 import paths  # noqa: F401  (sys.path for slc)
from p3.workload import corpus, window_schedule

NY = ZoneInfo("America/New_York")
HARD = ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException")


def tpot_ms(e: dict) -> float | None:
    """Mean time per output token after the first: (e2e - ttft) / (output_tokens - 1)."""
    if e.get("ttft_ms") is None or e.get("e2e_ms") is None or (e.get("output_tokens") or 0) < 2:
        return None
    return (e["e2e_ms"] - e["ttft_ms"]) / (e["output_tokens"] - 1)


def net_bytes() -> tuple[int, int] | None:
    try:
        rx = tx = 0
        for ln in Path("/proc/net/dev").read_text().splitlines()[2:]:
            name, rest = ln.split(":", 1)
            if name.strip() == "lo":
                continue
            f = rest.split()
            rx, tx = rx + int(f[0]), tx + int(f[8])
        return rx, tx
    except OSError:
        return None


class Dispatcher:
    """Bounded-concurrency open-loop dispatcher (pure bookkeeping is unit-tested with a fake invoke)."""

    def __init__(self, invoke, *, max_in_flight: int, abort_share: float, clock=time.time) -> None:
        self.invoke, self.cap, self.abort_share, self.clock = invoke, max_in_flight, abort_share, clock
        self.lock = threading.Lock()
        self.in_flight = 0
        self.events: list[dict] = []
        self.recent: deque = deque()
        self.stop_reason: str | None = None
        self.phase_abort: dict[str, str] = {}

    def try_start(self) -> int | None:
        with self.lock:
            if self.in_flight >= self.cap:
                return None
            self.in_flight += 1
            return self.in_flight

    def finish(self, ev: dict) -> None:
        with self.lock:
            self.in_flight -= 1
            self.events.append(ev)
            now = self.clock()
            self.recent.append((now, ev.get("phase"), ev.get("http_status") in (429, 503)))
            while self.recent and self.recent[0][0] < now - 30:
                self.recent.popleft()
            if ev.get("daily_quota_exhausted"):
                self.stop_reason = self.stop_reason or "daily token quota exhausted"
            elif ev.get("error_code") in HARD:
                self.stop_reason = self.stop_reason or f"credentials: {ev['error_code']}"
            ph = ev.get("phase")
            xs = [b for _, p, b in self.recent if p == ph]
            if len(xs) >= 10 and sum(xs) / len(xs) > self.abort_share and ph not in self.phase_abort:
                self.phase_abort[ph] = f">{self.abort_share:.0%} 429/503 in last 30 s"

    def skipped(self, r: dict, target: float) -> None:
        with self.lock:
            self.events.append({**r, "cap_skipped": True, "scheduled_ts": target, "success": False,
                                "in_flight_at_start": self.in_flight})

    def run(self, rows: list[dict], t0: float, executor, *, sleep=time.sleep) -> int:
        sent = 0
        for r in rows:
            target = t0 + r["t"]
            while True:
                d = target - self.clock()
                if d <= 0:
                    break
                sleep(d - 0.002 if d > 0.004 else 0)
            if self.stop_reason:
                break
            if r["phase"] in self.phase_abort:
                continue
            inf = self.try_start()
            if inf is None:
                self.skipped(r, target)
                continue
            executor.submit(self.invoke, r, target, inf)
            sent += 1
        return sent


def run_window(spec: dict, prefix: Path) -> dict:  # pragma: no cover - AWS
    from slc.capacity.realistic import _ConnCounter, open_fds, rss_mb, tcp_established
    from slc.reservation.client import invoke_stream, make_bedrock_client

    cfg = spec["cfg"]
    wl, w = cfg["workload"], cfg["window"]
    counter = _ConnCounter()
    lg = logging.getLogger("urllib3.connectionpool")
    lg.setLevel(logging.DEBUG)
    lg.addHandler(counter)
    lg.propagate = False
    client = make_bedrock_client(cfg["source_region"], max_workers=w["max_in_flight"] + 4,
                                 connect_timeout_s=wl["connect_timeout_s"], read_timeout_s=wl["read_timeout_s"],
                                 profile=cfg.get("identity") or None)
    prompts = corpus(cfg)
    S = float(spec["start_ts"])
    rows = window_schedule(cfg)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    meta = {"window": spec["window"], "start_ts": S, "start_utc": datetime.fromtimestamp(S, timezone.utc).isoformat(),
            "start_local": datetime.fromtimestamp(S, NY).isoformat(),
            "weekday_local": datetime.fromtimestamp(S, NY).strftime("%A"), "weekday_utc": datetime.fromtimestamp(S, timezone.utc).strftime("%A"),
            "is_weekend_local": datetime.fromtimestamp(S, NY).weekday() >= 5, "pid": os.getpid(), "warmup": []}

    # warm-up (identical every window): open TLS connections without billing tokens
    while time.time() < S - w["warmup_lead_s"]:
        time.sleep(min(1.0, S - w["warmup_lead_s"] - time.time()))
    for _ in range(w["warmup_calls"]):
        ev = invoke_stream(client, model_id=cfg["model_id"], prompt="warm-up", max_tokens=10001,
                           inference_config={"temperature": 0.0}, burndown_rate=1.0, meta={"phase": "warmup"})
        meta["warmup"].append({k: ev.get(k) for k in ("error_code", "http_status", "e2e_ms", "aws_request_id")})

    def invoke(r: dict, target: float, inf: int) -> None:
        ev = invoke_stream(client, model_id=cfg["model_id"], prompt=prompts[r["prompt_index"]], max_tokens=wl["max_tokens"],
                           inference_config={"temperature": wl["temperature"], "topP": wl["top_p"]}, burndown_rate=1.0,
                           meta={"window": spec["window"], "phase": r["phase"], "seq": r["seq"],
                                 "prompt_index": r["prompt_index"], "scheduled_ts": target, "t": r["t"],
                                 "in_flight_at_start": inf})
        ev["dispatch_lag_ms"] = (ev["start_ts"] - target) * 1000
        ev["tpot_ms"] = tpot_ms(ev)
        ev["start_utc"] = datetime.fromtimestamp(ev["start_ts"], timezone.utc).isoformat()
        ev["start_local"] = datetime.fromtimestamp(ev["start_ts"], NY).isoformat()
        ev["timeout"] = "timeout" in (ev.get("error_code") or "").lower() or "timed out" in (ev.get("error_message") or "").lower()
        D.finish(ev)

    D = Dispatcher(invoke, max_in_flight=w["max_in_flight"], abort_share=cfg["safety"]["abort_phase_if_429_503_share_over"])
    done = threading.Event()
    samples: list[dict] = []

    def sampler() -> None:
        last, lt, ln = os.times(), time.time(), net_bytes()
        while not done.is_set():
            time.sleep(1.0)
            now, nt, nn = os.times(), time.time(), net_bytes()
            samples.append({"ts": nt, "in_flight": D.in_flight, "cpu_cores": (now.user - last.user + now.system - last.system) / (nt - lt),
                            "loadavg1": os.getloadavg()[0], "rss_mb": rss_mb(), "fds": open_fds(), "tcp443": tcp_established(),
                            "new_conns": counter.new, "dropped_conns": counter.dropped,
                            "net_rx_Bps": (nn[0] - ln[0]) / (nt - lt) if nn and ln else None,
                            "net_tx_Bps": (nn[1] - ln[1]) / (nt - lt) if nn and ln else None})
            last, lt, ln = now, nt, nn

    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    late = time.time() - S
    meta["dispatcher_start_late_s"] = late
    with ThreadPoolExecutor(max_workers=w["max_in_flight"]) as ex:
        meta["n_sent"] = D.run(rows, S, ex)
        deadline = time.time() + w["drain_s"]
        while D.in_flight and time.time() < deadline:
            time.sleep(0.5)
        meta["drain_incomplete"] = D.in_flight
        ex.shutdown(wait=False, cancel_futures=True)
    done.set()
    th.join()
    with D.lock:
        events = list(D.events)
    meta.update({"n_scheduled": len(rows), "n_events": len(events), "n_cap_skipped": sum(1 for e in events if e.get("cap_skipped")),
                 "stop_reason": D.stop_reason, "phase_abort": D.phase_abort, "new_connections": counter.new,
                 "dropped_connections": counter.dropped, "end_ts": time.time()})
    with open(f"{prefix}.requests.jsonl", "w", encoding="utf-8") as fh:
        for e in sorted(events, key=lambda e: (e.get("scheduled_ts") or 0)):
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
    a = ap.parse_args(argv)
    run_window(json.loads(a.spec.read_text()), a.out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
