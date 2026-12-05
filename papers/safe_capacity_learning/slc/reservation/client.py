"""Independent Bedrock ConverseStream client (E1 driver, E2 background load).

It bypasses the gateway entirely. SDK retries are disabled so every provider
response, including each ThrottlingException, is one recorded event. A
ThrottlingException is a measurement and is never retried. "Too many tokens
per day" is not congestion: it trips the guard and stops the run.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from slc.reservation.prompts import messages_for
from slc.reservation.quota import final_consumption, initial_reservation
from slc.reservation.schedule import Arrival

DAILY_QUOTA_MARKER = "too many tokens per day"
# 2026-12-05 (capacity phase, P0 audit): error responses did not record the AWS request id,
# so 503s could not be matched to AWS-side records. Keep the request id and the x-amz* /
# x-amzn* response headers (no credentials are ever in response headers) for every call.
KEEP_HEADER_PREFIXES = ("x-amz",)


def _headers(md: dict) -> dict:
    h = md.get("HTTPHeaders") or {}
    return {k: v for k, v in h.items() if k.lower().startswith(KEEP_HEADER_PREFIXES)}
THROTTLE_CODES = {"ThrottlingException", "TooManyRequestsException", "ServiceQuotaExceededException"}

# AWS does not publish a machine-readable throttle cause. These are the
# message phrases Bedrock has been observed to return; anything else is
# classified "unknown" rather than guessed. The raw message is always kept.
_CAUSE_PHRASES = (
    ("daily_quota", "too many tokens per day"),
    ("tpm", "too many tokens"),
    ("rpm", "too many requests"),
)


def classify_throttle(code: str | None, message: str | None) -> str | None:
    """None for non-throttles; else daily_quota | tpm | rpm | service_unavailable | unknown."""
    if code == "ServiceUnavailableException":
        return "service_unavailable"
    if code not in THROTTLE_CODES:
        return None
    text = (message or "").lower()
    for cause, phrase in _CAUSE_PHRASES:
        if phrase in text:
            return cause
    return "unknown"


class RateLimiter:
    """Independent arrival-rate cap: at most `rpm` dispatches per minute,
    spaced at least 60/rpm seconds apart (shared by all workers)."""

    def __init__(self, rpm: float, *, clock=time.monotonic, sleep=time.sleep) -> None:
        if rpm <= 0:
            raise ValueError("rpm must be positive")
        self.interval = 60.0 / rpm
        self._next = 0.0
        self._lock = threading.Lock()
        self._clock = clock
        self._sleep = sleep

    def acquire(self) -> float:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self.interval
        wait = slot - now
        if wait > 0:
            self._sleep(wait)
        return wait


def quota_aware_concurrency(*, rpm_quota: float, latency_s: float, rpm_fractions: list[float]) -> list[dict]:
    """Concurrency c expected to produce rate f x RPM given observed latency L
    (c ~ lambda x L). The rate limiter still caps the actual arrival rate,
    because concurrency is not RPM: if latency drops, c workers would exceed it."""
    import math

    out = []
    for f in rpm_fractions:
        lam = f * rpm_quota / 60.0
        c = max(1, math.ceil(lam * latency_s))
        out.append({"rpm_fraction": f, "target_rpm": f * rpm_quota, "concurrency": c,
                    "expected_rpm_unlimited": c / latency_s * 60.0, "rate_cap_rpm": f * rpm_quota})
    return out


def make_bedrock_client(region: str, *, max_workers: int, connect_timeout_s: float, read_timeout_s: float,
                        profile: str | None = None):  # pragma: no cover - AWS
    import boto3
    from botocore.config import Config

    cfg = Config(
        region_name=region,
        retries={"total_max_attempts": 1, "mode": "standard"},  # no hidden SDK retries
        max_pool_connections=max_workers,
        connect_timeout=connect_timeout_s,
        read_timeout=read_timeout_s,
    )
    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    return session.client("bedrock-runtime", config=cfg)


@dataclass
class GuardLimits:
    max_requests: int
    max_reserved_tokens: float
    max_cost_usd: float
    max_duration_s: float
    input_per_million: float
    output_per_million: float
    stop_file: Path | None = None
    abort_if_throttle_rate_over: float = 0.9
    throttle_window_s: float = 60.0


@dataclass
class Guard:
    """Per-run emergency limits. stop() is sticky; reasons are recorded."""

    limits: GuardLimits
    started: float = field(default_factory=time.monotonic)
    requests: int = 0
    reserved_tokens: float = 0.0
    cost_usd: float = 0.0
    stopped_reason: str | None = None
    daily_quota_hit: bool = False
    _recent: deque = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def stop(self, reason: str) -> None:
        with self._lock:
            if self.stopped_reason is None:
                self.stopped_reason = reason

    def admit(self, reservation: int, est_input: int, est_output: float) -> bool:
        """Called before dispatching a request. False = do not send."""
        lim = self.limits
        if self.stopped_reason:
            return False
        if lim.stop_file is not None and lim.stop_file.exists():
            self.stop("emergency-stop-file")
            return False
        if time.monotonic() - self.started > lim.max_duration_s:
            self.stop("max-duration")
            return False
        with self._lock:
            if self.requests + 1 > lim.max_requests:
                self.stopped_reason = "max-requests"
                return False
            if self.reserved_tokens + reservation > lim.max_reserved_tokens:
                self.stopped_reason = "max-reserved-tokens"
                return False
            est = est_input / 1e6 * lim.input_per_million + est_output / 1e6 * lim.output_per_million
            if self.cost_usd + est > lim.max_cost_usd:
                self.stopped_reason = "max-estimated-cost"
                return False
            self.requests += 1
            self.reserved_tokens += reservation
            self.cost_usd += est
        return True

    def record_outcome(self, event: dict) -> None:
        now = time.monotonic()
        with self._lock:
            self._recent.append((now, bool(event.get("throttled"))))
            while self._recent and self._recent[0][0] < now - self.limits.throttle_window_s:
                self._recent.popleft()
            n = len(self._recent)
            span = now - self.started
            if n >= 20 and span >= self.limits.throttle_window_s:
                rate = sum(1 for _, t in self._recent if t) / n
                if rate > self.limits.abort_if_throttle_rate_over:
                    self.stopped_reason = self.stopped_reason or "sustained-throttling"
        if event.get("daily_quota_exhausted"):
            self.daily_quota_hit = True
            self.stop("daily-quota-exhausted")


def invoke_stream(
    client,
    *,
    model_id: str,
    prompt: str,
    max_tokens: int,
    inference_config: dict,
    burndown_rate: float,
    meta: dict,
    clock=time.time,
) -> dict:
    """One ConverseStream call -> one event dict (RESULTS: reservation schema)."""
    request_id = meta.get("request_id") or str(uuid.uuid4())
    start = clock()
    event = {
        "record_type": "reservation_request",
        "request_id": request_id,
        **meta,
        "max_tokens": int(max_tokens),
        "start_ts": start,
        "first_token_ts": None,
        "end_ts": None,
        "ttft_ms": None,
        "e2e_ms": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "stop_reason": None,
        "http_status": None,
        "error_code": None,
        "error_message": None,
        "throttled": False,
        "throttle_cause": None,
        "daily_quota_exhausted": False,
        "retry_count": 0,
        "aws_request_id": None,
        "response_headers": None,
        "provider_latency_ms": None,
    }
    try:
        resp = client.converse_stream(
            modelId=model_id,
            messages=messages_for(prompt),
            inferenceConfig={**inference_config, "maxTokens": int(max_tokens)},
        )
        md = resp.get("ResponseMetadata") or {}
        event["http_status"] = md.get("HTTPStatusCode", 200)
        event["retry_count"] = int(md.get("RetryAttempts", 0) or 0)
        event["aws_request_id"] = md.get("RequestId")
        event["response_headers"] = _headers(md)
        for ev in resp.get("stream") or []:
            if "contentBlockDelta" in ev and event["first_token_ts"] is None:
                event["first_token_ts"] = clock()
            elif "messageStop" in ev:
                event["stop_reason"] = ev["messageStop"].get("stopReason")
            elif "metadata" in ev:
                usage = ev["metadata"].get("usage") or {}
                event["input_tokens"] = usage.get("inputTokens")
                event["output_tokens"] = usage.get("outputTokens")
                event["cache_read_tokens"] = usage.get("cacheReadInputTokens", 0)
                event["cache_write_tokens"] = usage.get("cacheWriteInputTokens", 0)
                event["provider_latency_ms"] = (ev["metadata"].get("metrics") or {}).get("latencyMs")
            elif any(k.endswith("Exception") for k in ev):
                # Errors can also arrive inside the event stream.
                code = next(k for k in ev if k.endswith("Exception"))
                _mark_error(event, code[0].upper() + code[1:], str(ev[code]))
    except Exception as exc:  # noqa: BLE001 - classify every failure
        resp = getattr(exc, "response", None) or {}
        err = resp.get("Error") or {}
        md = resp.get("ResponseMetadata") or {}
        event["http_status"] = md.get("HTTPStatusCode")
        event["retry_count"] = int(md.get("RetryAttempts", 0) or 0)
        event["aws_request_id"] = md.get("RequestId")
        event["response_headers"] = _headers(md) if md else None
        _mark_error(event, err.get("Code") or type(exc).__name__, err.get("Message") or str(exc))
    end = clock()
    event["end_ts"] = end
    event["e2e_ms"] = (end - start) * 1000.0
    if event["first_token_ts"] is not None:
        event["ttft_ms"] = (event["first_token_ts"] - start) * 1000.0
    finalize_event(event, burndown_rate=burndown_rate)
    return event


def _mark_error(event: dict, code: str, message: str) -> None:
    event["error_code"] = code
    event["error_message"] = (message or "")[:300]
    event["throttle_cause"] = classify_throttle(code, message)
    if code in THROTTLE_CODES:
        event["throttled"] = True
        event["http_status"] = event["http_status"] or 429
        if DAILY_QUOTA_MARKER in (message or "").lower():
            event["daily_quota_exhausted"] = True


def finalize_event(event: dict, *, burndown_rate: float) -> dict:
    """Add nominal reservation and estimated final consumption."""
    planned_input = event.get("planned_input_tokens")
    inp = event["input_tokens"] if event.get("input_tokens") is not None else planned_input
    event["nominal_reservation"] = initial_reservation(inp or 0, event["max_tokens"]) if inp is not None else None
    if event.get("input_tokens") is not None and event.get("output_tokens") is not None:
        event["estimated_consumption"] = final_consumption(
            event["input_tokens"],
            event["output_tokens"],
            cache_write_tokens=event.get("cache_write_tokens") or 0,
            burndown_rate=burndown_rate,
        )
        event["reservation_minus_consumption"] = event["nominal_reservation"] - event["estimated_consumption"]
    else:
        event["estimated_consumption"] = None
        event["reservation_minus_consumption"] = None
    event["success"] = event.get("error_code") is None and event.get("output_tokens") is not None
    return event


def run_open_loop(
    client,
    arrivals: list[Arrival],
    *,
    prompts: list[str],
    planned_input_tokens: int,
    planned_output_tokens: int,
    max_tokens: int,
    model_id: str,
    inference_config: dict,
    burndown_rate: float,
    guard: Guard,
    max_workers: int,
    meta: dict,
    sleep=time.sleep,
    clock=time.time,
) -> list[dict]:  # pragma: no cover - exercised through the integration test with a fake client
    """Dispatch at the scheduled times regardless of completions (open loop)."""
    events: list[dict] = []
    lock = threading.Lock()
    t0 = clock()

    def work(a: Arrival, lag_ms: float, mt: int) -> None:
        ev = invoke_stream(
            client,
            model_id=model_id,
            prompt=prompts[a.prompt_index],
            max_tokens=mt,
            inference_config=inference_config,
            burndown_rate=burndown_rate,
            meta={**meta, "seq": a.seq, "scheduled_t": a.t, "dispatch_lag_ms": lag_ms,
                  "prompt_index": a.prompt_index, "planned_input_tokens": planned_input_tokens},
            clock=clock,
        )
        ev["t"] = ev["start_ts"] - t0
        guard.record_outcome(ev)
        with lock:
            events.append(ev)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for a in arrivals:
            delay = t0 + a.t - clock()
            if delay > 0:
                sleep(delay)
            mt = a.max_tokens or max_tokens
            if not guard.admit(planned_input_tokens + mt, planned_input_tokens, planned_output_tokens):
                break
            lag_ms = max(0.0, (clock() - (t0 + a.t)) * 1000.0)
            pool.submit(work, a, lag_ms, mt)
    events.sort(key=lambda e: e["seq"])
    return events


def run_closed_loop(
    client,
    *,
    concurrency: int,
    duration_s: float,
    prompts: list[str],
    planned_input_tokens: int,
    planned_output_tokens: int,
    max_tokens: int,
    model_id: str,
    inference_config: dict,
    burndown_rate: float,
    guard: Guard,
    meta: dict,
    rate_limit_rpm: float,
    clock=time.time,
    limiter: RateLimiter | None = None,
) -> list[dict]:  # pragma: no cover - AWS path
    """N workers, each sends its next request when the previous one finishes.

    Concurrency is not RPM: an independent rate limiter caps dispatches at
    rate_limit_rpm whatever the latency turns out to be."""
    limiter = limiter or RateLimiter(rate_limit_rpm)
    events: list[dict] = []
    lock = threading.Lock()
    t0 = clock()
    counter = iter(range(10**9))

    def worker(wid: int) -> None:
        while clock() - t0 < duration_s:
            waited = limiter.acquire()
            if clock() - t0 >= duration_s:
                return
            if not guard.admit(planned_input_tokens + max_tokens, planned_input_tokens, planned_output_tokens):
                return
            with lock:
                seq = next(counter)
            ev = invoke_stream(
                client, model_id=model_id, prompt=prompts[seq % len(prompts)], max_tokens=max_tokens,
                inference_config=inference_config, burndown_rate=burndown_rate,
                meta={**meta, "seq": seq, "worker": wid, "prompt_index": seq % len(prompts),
                      "planned_input_tokens": planned_input_tokens, "dispatch_lag_ms": 0.0,
                      "rate_limiter_wait_ms": waited * 1000.0},
                clock=clock,
            )
            ev["t"] = ev["start_ts"] - t0
            guard.record_outcome(ev)
            with lock:
                events.append(ev)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(concurrency)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    events.sort(key=lambda e: e["seq"])
    return events
