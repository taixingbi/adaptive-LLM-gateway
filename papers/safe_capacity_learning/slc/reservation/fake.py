"""Synthetic quota models for dry-run validation. NOT measurements.

Three hypotheses about how Bedrock enforces TPM against reservations:

  none      only actual consumption counts (reservations irrelevant)
  window    reservations made in a fixed minute count against that minute,
            unused tokens are not returned within the minute
  inflight  a bucket of size Q refilling at Q/60 per second; a request needs
            its full reservation available at start, and returns
            (reservation - consumption) when it finishes

Dry-run events carry `synthetic: true` and `quota_model`, and the analysis
labels every dry-run artefact "synthetic". The E1 pipeline must produce
different conclusions under these models; that is what the tests check.
"""

from __future__ import annotations

import heapq
import math
import random
from dataclasses import dataclass

from slc.reservation.client import finalize_event
from slc.reservation.schedule import Arrival


@dataclass
class FakeProviderConfig:
    quota_model: str = "inflight"  # none | window | inflight
    quota_tpm: float = 8_000_000
    output_mean: float = 100.0
    output_sd: float = 10.0
    ttft_base_ms: float = 250.0
    ttft_per_input_ms: float = 0.05
    decode_tokens_per_s: float = 180.0
    latency_sigma: float = 0.2


def simulate_open_loop(
    arrivals: list[Arrival],
    *,
    input_tokens: list[int],
    max_tokens: int,
    cfg: FakeProviderConfig,
    seed: str,
    burndown_rate: float = 1.0,
    meta: dict | None = None,
) -> list[dict]:
    """Virtual-time run; same event schema as the real client."""
    if cfg.quota_model not in {"none", "window", "inflight"}:
        raise ValueError(cfg.quota_model)
    rng = random.Random(f"fake:{seed}")
    q = cfg.quota_tpm
    bucket = q
    last_t = 0.0
    minute_used: dict[int, float] = {}
    refunds: list[tuple[float, float]] = []  # (time, tokens) for inflight
    events = []
    for a in arrivals:
        t = a.t
        mt = a.max_tokens or max_tokens
        inp = input_tokens[a.prompt_index % len(input_tokens)]
        out = max(1, int(round(rng.gauss(cfg.output_mean, cfg.output_sd))))
        stop = "end_turn"
        if out >= mt:
            out, stop = mt, "max_tokens"
        reservation = inp + mt
        consumption = inp + out * burndown_rate
        ttft = (cfg.ttft_base_ms + cfg.ttft_per_input_ms * inp) * math.exp(rng.gauss(0, cfg.latency_sigma))
        dur = ttft / 1000.0 + out / cfg.decode_tokens_per_s
        throttled = False
        if cfg.quota_model == "window":
            m = int(t // 60)
            if minute_used.get(m, 0.0) + reservation > q:
                throttled = True
            else:
                minute_used[m] = minute_used.get(m, 0.0) + reservation
        elif cfg.quota_model == "inflight":
            while refunds and refunds[0][0] <= t:
                _, tok = heapq.heappop(refunds)
                bucket = min(q, bucket + tok)
            bucket = min(q, bucket + (t - last_t) * q / 60.0)
            last_t = t
            if bucket < reservation:
                throttled = True
            else:
                bucket -= reservation
                heapq.heappush(refunds, (t + dur, reservation - consumption))
        else:  # none: consumption-only minute window
            m = int(t // 60)
            if minute_used.get(m, 0.0) + consumption > q:
                throttled = True
            else:
                minute_used[m] = minute_used.get(m, 0.0) + consumption
        ev = {
            "record_type": "reservation_request",
            "request_id": f"synthetic-{seed}-{a.seq}",
            **(meta or {}),
            "synthetic": True,
            "quota_model": cfg.quota_model,
            "seq": a.seq,
            "scheduled_t": t,
            "t": t,
            "dispatch_lag_ms": 0.0,
            "prompt_index": a.prompt_index,
            "planned_input_tokens": inp,
            "max_tokens": mt,
            "start_ts": t,
            "retry_count": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "aws_request_id": None,
            "provider_latency_ms": None,
        }
        if throttled:
            ev.update(
                {
                    "first_token_ts": None, "end_ts": t + 0.03, "ttft_ms": None, "e2e_ms": 30.0,
                    "input_tokens": None, "output_tokens": None, "stop_reason": None, "http_status": 429,
                    "error_code": "ThrottlingException", "error_message": "Too many tokens, please wait before trying again.",
                    "throttled": True, "daily_quota_exhausted": False,
                }
            )
        else:
            ev.update(
                {
                    "first_token_ts": t + ttft / 1000.0, "end_ts": t + dur, "ttft_ms": ttft, "e2e_ms": dur * 1000.0,
                    "input_tokens": inp, "output_tokens": out, "stop_reason": stop, "http_status": 200,
                    "error_code": None, "error_message": None, "throttled": False, "daily_quota_exhausted": False,
                }
            )
        events.append(finalize_event(ev, burndown_rate=burndown_rate))
    return events


class FakeStreamClient:
    """Stands in for boto3 bedrock-runtime in unit tests of the real client path."""

    def __init__(self, *, output_tokens: int = 100, input_tokens: int = 500, error: tuple[str, str] | None = None,
                 stream_error: str | None = None, stop_reason: str = "end_turn") -> None:
        self.output_tokens = output_tokens
        self.input_tokens = input_tokens
        self.error = error
        self.stream_error = stream_error
        self.stop_reason = stop_reason
        self.calls: list[dict] = []

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            from botocore.exceptions import ClientError

            code, msg = self.error
            raise ClientError({"Error": {"Code": code, "Message": msg}, "ResponseMetadata": {"HTTPStatusCode": 429, "RetryAttempts": 0}}, "ConverseStream")
        out = min(self.output_tokens, kwargs["inferenceConfig"]["maxTokens"])
        stop = "max_tokens" if out < self.output_tokens else self.stop_reason
        stream = [{"messageStart": {"role": "assistant"}}, {"contentBlockDelta": {"delta": {"text": "x"}}}]
        if self.stream_error:
            stream.append({self.stream_error: {"message": "stream failed"}})
        else:
            stream += [
                {"messageStop": {"stopReason": stop}},
                {"metadata": {"usage": {"inputTokens": self.input_tokens, "outputTokens": out}, "metrics": {"latencyMs": 420}}},
            ]
        return {"ResponseMetadata": {"HTTPStatusCode": 200, "RetryAttempts": 0, "RequestId": "req-1"}, "stream": stream}


class FakeQuotaClient:
    """Thread-safe, real-time (scaled) quota model for integration tests.

    hypothesis: H0 | H1 | H2_bucket | H2_window. The bucket holds q tokens and
    refills at q per minute_s seconds. SYNTHETIC: tests only.
    """

    def __init__(self, *, q: float, hypothesis: str, latency_s: float = 0.1, tau_s: float = 0.5, minute_s: float = 0.6,
                 output_tokens: int = 5, input_tokens: int = 100) -> None:
        import threading
        import time as _t

        self.q, self.h, self.lat, self.tau, self.minute = q, hypothesis, latency_s, tau_s, minute_s
        self.out, self.inp = output_tokens, input_tokens
        self.level, self.last = q, _t.monotonic()
        self.window: dict[int, float] = {}
        self.lock = threading.Lock()
        self._t = _t

    def _refill(self, now: float) -> None:
        self.level = min(self.q, self.level + (now - self.last) * self.q / self.minute)
        self.last = now

    def _refund(self, tokens: float) -> None:
        with self.lock:
            self._refill(self._t.monotonic())
            self.level = min(self.q, self.level + tokens)

    def converse_stream(self, **kw):
        import threading

        from botocore.exceptions import ClientError

        mt = kw["inferenceConfig"]["maxTokens"]
        res, cons = self.inp + mt, self.inp + min(self.out, mt)
        now = self._t.monotonic()
        with self.lock:
            if self.h == "H2_window":
                w = int(now // self.minute)
                ok = self.window.get(w, 0.0) + res <= self.q
                if ok:
                    self.window[w] = self.window.get(w, 0.0) + res
            else:
                self._refill(now)
                need = cons if self.h == "H0" else res
                ok = self.level >= need
                if ok:
                    self.level -= need
        if not ok:
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "Too many tokens, please wait before trying again."},
                               "ResponseMetadata": {"HTTPStatusCode": 429, "RetryAttempts": 0}}, "ConverseStream")
        self._t.sleep(self.lat)
        if self.h in ("H1", "H2_bucket"):
            delay = self.tau if self.h == "H2_bucket" else 0.0
            if delay:
                threading.Timer(delay, self._refund, args=(res - cons,)).start()
            else:
                self._refund(res - cons)
        stream = [{"contentBlockDelta": {"delta": {"text": "x"}}}, {"messageStop": {"stopReason": "end_turn"}},
                  {"metadata": {"usage": {"inputTokens": self.inp, "outputTokens": min(self.out, mt)}}}]
        return {"ResponseMetadata": {"HTTPStatusCode": 200, "RetryAttempts": 0}, "stream": stream}
