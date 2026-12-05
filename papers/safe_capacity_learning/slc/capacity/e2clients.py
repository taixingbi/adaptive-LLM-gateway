"""E2 application A: an independent foreground client (own OS process, own boto3 session/client).

    python -m slc.capacity.e2clients foreground --window-id ID --start T0 --end T1 --rate 5 --max-tokens 128 --out FILE

Open loop: request k is scheduled at T0 + k / rate whatever happened before
(no feedback from errors or latency, no retries). A is given only its own
schedule; it never reads the background client's files or state. Started by
slc.capacity.runner, which itself refuses to run without an approved budget.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def schedule(start: float, end: float, rate: float) -> list[float]:
    n = int((end - start) * rate)
    return [start + k / rate for k in range(n)]


def foreground(window_id: str, start: float, end: float, rate: float, max_tokens: int, max_in_flight: int, out: Path,
               *, profile: str = "research-admin", region: str = "us-east-1",
               model_id: str = "us.amazon.nova-micro-v1:0") -> int:  # pragma: no cover - AWS
    from slc.reservation.client import invoke_stream, make_bedrock_client
    from slc.reservation.prompts import estimate_tokens, prompt_set

    c = make_bedrock_client(region, max_workers=max_in_flight + 4, connect_timeout_s=10, read_timeout_s=120, profile=profile)
    prompt = prompt_set(1)[0]
    lock = threading.Lock()
    out.parent.mkdir(parents=True, exist_ok=True)
    fh = out.open("a", encoding="utf-8")

    def one(k: int, at: float) -> None:
        ev = invoke_stream(c, model_id=model_id, prompt=prompt, max_tokens=max_tokens,
                           inference_config={"temperature": 0.0, "topP": 1.0}, burndown_rate=1.0,
                           meta={"window_id": window_id, "role": "foreground", "seq": k, "scheduled_ts": at,
                                 "planned_input_tokens": estimate_tokens(prompt), "experiment": "E2P"})
        ev["dispatch_lateness_s"] = ev["start_ts"] - at
        with lock:
            fh.write(json.dumps(ev, default=str) + "\n")
            fh.flush()

    with ThreadPoolExecutor(max_workers=max_in_flight) as ex:
        for k, at in enumerate(schedule(start, end, rate)):
            time.sleep(max(0.0, at - time.time()))
            ex.submit(one, k, at)
    fh.close()
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("role", choices=["foreground"])
    ap.add_argument("--window-id", required=True)
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--end", type=float, required=True)
    ap.add_argument("--rate", type=float, required=True)
    ap.add_argument("--max-tokens", type=int, default=128)
    ap.add_argument("--max-in-flight", type=int, default=64)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    return foreground(a.window_id, a.start, a.end, a.rate, a.max_tokens, a.max_in_flight, a.out)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
