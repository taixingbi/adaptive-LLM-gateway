"""Discrete-event simulator of the gateway in front of an opaque provider.

Purpose: dry-run validation of controllers, logging, metrics and plots
without AWS. It is NOT evidence about Bedrock. The provider model is
stylised (see configs/simulator.yaml).

Fidelity to the real gateway:
  * Per-request admission calls the gateway's own policy objects
    (app.admission.get_policy) with a RequestContext built exactly as
    gateway/app/main.py::_admit builds it.
  * Tenant/platform TPM and tenant RPM use fixed one-minute windows, like
    QuotaCounters; tenant concurrency is held for the request's lifetime.
  * QUEUE decisions are re-polled until wait >= tenant TTFT SLO, then become
    REJECT/queue-timeout, as in the gateway.
  * Controller observations are recorded at the moment the gateway calls
    observe(): at finish time for admitted requests, decision time otherwise.
  * C_hat is stored as an integer after every decision, as Redis stores it.
"""

from __future__ import annotations

import heapq
import math
import random
from collections import defaultdict, deque
from dataclasses import dataclass, field

from slc.workloads import Arrival, Workload, generate_arrivals

from app.admission.base import RequestContext, get_policy  # noqa: E402
from app.capacity.controllers import ControlDecision  # noqa: E402
from app.capacity.stats import WindowStats  # noqa: E402


@dataclass
class ProviderConfig:
    headroom_tpm: float = 3_000_000
    throttle_slope: float = 3.0
    max_throttle_p: float = 0.9
    base_5xx_p: float = 0.0005
    ttft_base_ms: float = 220.0
    ttft_ms_per_input_token: float = 0.05
    ttft_congestion_knee: float = 0.8
    ttft_congestion_gain: float = 2.0
    ttft_lognormal_sigma: float = 0.25
    output_fraction: tuple[float, float] = (0.6, 1.0)
    decode_tokens_per_s: float = 200.0
    schedule: list[dict] = field(default_factory=list)  # [{start_s, end_s, multiplier}]

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ProviderConfig":
        raw = dict(raw or {})
        if "output_fraction" in raw:
            raw["output_fraction"] = tuple(raw["output_fraction"])
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


@dataclass
class GatewaySimConfig:
    queue_poll_s: float = 0.1
    estimated_backend_ttft_ms: float = 400.0
    tenant_weight_sum: int = 190


@dataclass
class ProviderOutcome:
    bedrock_429: bool
    bedrock_5xx: bool
    ttft_ms: float | None
    output_tokens: int
    duration_s: float
    util: float


class SimProvider:
    """Hidden-headroom provider. Controllers never read anything from here."""

    def __init__(self, cfg: ProviderConfig, workload: Workload, rng: random.Random) -> None:
        self.cfg = cfg
        self.workload = workload
        self.rng = rng
        self._window: deque[tuple[float, int]] = deque()
        self._sum = 0

    def headroom(self, t: float) -> float:
        mult = 1.0
        for item in self.cfg.schedule:
            if float(item["start_s"]) <= t < float(item["end_s"]):
                mult = float(item["multiplier"])
        return self.cfg.headroom_tpm * mult

    def _background_tokens_last_minute(self, t: float) -> float:
        total = 0.0
        lo = t - 60.0
        for b in self.workload.background:
            overlap = max(0.0, min(t, b.end_s) - max(lo, b.start_s))
            total += b.sim_tpm * overlap / 60.0
        return total

    def utilisation(self, t: float, extra_tokens: int = 0) -> float:
        while self._window and self._window[0][0] <= t - 60.0:
            self._sum -= self._window.popleft()[1]
        used = self._sum + extra_tokens + self._background_tokens_last_minute(t)
        return used / max(self.headroom(t), 1.0)

    def forward(self, t: float, input_tokens: int, max_tokens: int) -> ProviderOutcome:
        c = self.cfg
        lo, hi = c.output_fraction
        out_tokens = max(1, int(round(self.rng.uniform(lo, hi) * max_tokens)))
        tokens = input_tokens + out_tokens
        util = self.utilisation(t, tokens)
        p429 = min(c.max_throttle_p, max(0.0, c.throttle_slope * (util - 1.0)))
        if self.rng.random() < p429:
            return ProviderOutcome(True, False, None, 0, 0.05, util)
        if self.rng.random() < c.base_5xx_p:
            return ProviderOutcome(False, True, None, 0, 0.2, util)
        self._window.append((t, tokens))
        self._sum += tokens
        congestion = 1.0 + c.ttft_congestion_gain * max(0.0, util - c.ttft_congestion_knee)
        noise = math.exp(self.rng.gauss(0.0, c.ttft_lognormal_sigma))
        ttft = (c.ttft_base_ms + c.ttft_ms_per_input_token * input_tokens) * congestion * noise
        duration = ttft / 1000.0 + out_tokens / c.decode_tokens_per_s
        return ProviderOutcome(False, False, ttft, out_tokens, duration, util)


@dataclass
class SimResult:
    requests: list[dict]
    decisions: list[dict]
    capacity_trace: list[dict]
    phase_trace: list[dict]


_COMPLETE, _TICK, _REQUEST = 0, 1, 2


def simulate(
    workload: Workload,
    controller,
    *,
    gateway_policy: str,
    initial_capacity: float,
    provider_cfg: ProviderConfig,
    gateway_cfg: GatewaySimConfig,
    sim_seed: int,
    window_s: float = 15.0,
    arrivals: list[Arrival] | None = None,
) -> SimResult:
    policy = get_policy(gateway_policy)
    tenants = {p["tenant_id"]: p for p in workload.profiles}
    arrivals = generate_arrivals(workload) if arrivals is None else arrivals
    provider = SimProvider(provider_cfg, workload, random.Random(f"provider:{sim_seed}"))

    capacity = float(int(initial_capacity))
    platform_tpm: dict[int, int] = defaultdict(int)
    tenant_tpm: dict[tuple[str, int], int] = defaultdict(int)
    tenant_rpm: dict[tuple[str, int], int] = defaultdict(int)
    concurrency: dict[str, int] = defaultdict(int)
    windows: dict[int, WindowStats] = defaultdict(lambda: WindowStats(window_s=window_s))

    requests: list[dict] = []
    decisions: list[dict] = []
    trace: list[dict] = [{"t": 0.0, "capacity": capacity, "action": "init", "source": "init"}]

    heap: list[tuple[float, int, int, object]] = []
    seq = 0

    def push(t: float, kind: int, payload: object) -> None:
        nonlocal seq
        heapq.heappush(heap, (t, kind, seq, payload))
        seq += 1

    for idx, a in enumerate(arrivals):
        push(a.t, _REQUEST, {"arrival": a, "id": idx})
    k = 1
    while k * window_s <= workload.duration_s + 1e-9:
        push(k * window_s, _TICK, k)
        k += 1

    def observe(t: float, **kw) -> None:
        windows[int(t // window_s)].record(**kw)

    while heap:
        t, kind, _, payload = heapq.heappop(heap)
        if kind == _COMPLETE:
            concurrency[payload["tenant_id"]] -= 1
            observe(
                t,
                admitted=True,
                tier=payload["tier"],
                estimated_tokens=payload["estimated_tokens"],
                consumed_tokens=payload["consumed_tokens"],
                queue_ms=payload["queue_ms"],
                slo_met=payload["slo_met"],
                ttft_ms=payload["ttft_ms"],
                bedrock_429=payload["bedrock_429"],
                bedrock_5xx=payload["bedrock_5xx"],
            )
            continue
        if kind == _TICK:
            stats = windows.pop(payload - 1, WindowStats(window_s=window_s))
            decision: ControlDecision | None = controller.step(capacity, stats)
            if decision is not None:
                capacity = float(int(decision.capacity_after))
                rec = decision.to_dict()
                rec.update({"record_type": "controller", "t": t, "window_index": payload - 1})
                decisions.append(rec)
                trace.append({"t": t, "capacity": capacity, "action": decision.action, "source": decision.source})
            continue

        a: Arrival = payload["arrival"]
        tenant = tenants[a.tenant_id]
        minute = int(t // 60)
        estimated = a.input_tokens + a.max_tokens
        wait_ms = (t - a.t) * 1000.0
        ctx = RequestContext(
            tenant_id=a.tenant_id,
            tier=tenant["tier"],
            weight=tenant["weight"],
            estimated_tokens=estimated,
            wait_ms=wait_ms,
            ttft_slo_ms=tenant["ttft_slo_ms"],
            estimated_backend_ttft_ms=gateway_cfg.estimated_backend_ttft_ms,
            tenant_tpm_used=tenant_tpm[(a.tenant_id, minute)],
            tenant_tpm_limit=tenant["tpm_limit"],
            tenant_rpm_used=tenant_rpm[(a.tenant_id, minute)],
            tenant_rpm_limit=tenant["rpm_limit"],
            tenant_concurrency=concurrency[a.tenant_id],
            tenant_max_concurrency=tenant["max_concurrency"],
            platform_tpm_used=platform_tpm[minute],
            platform_tpm_budget=int(capacity),
            weight_sum=gateway_cfg.tenant_weight_sum,
        )
        decision = policy.decide(ctx)
        action, reason = decision.action, decision.reason
        if action == "QUEUE" and wait_ms < tenant["ttft_slo_ms"]:
            push(t + gateway_cfg.queue_poll_s, _REQUEST, payload)
            continue
        if action == "QUEUE":
            action, reason = "REJECT", "queue-timeout"

        event = {
            "record_type": "request",
            "request_id": payload["id"],
            "tenant_id": a.tenant_id,
            "tier": tenant["tier"],
            "phase": a.segment,
            "arrival_ts": a.t,
            "decision_ts": t,
            "queue_ms": wait_ms,
            "input_tokens": a.input_tokens,
            "max_tokens": a.max_tokens,
            "estimated_tokens": estimated,
            "output_tokens": 0,
            "decision": action,
            "reason": reason,
            "platform_tpm_budget": int(capacity),
            "ttft_ms": None,
            "slo_met": False,
            "bedrock_429": False,
            "bedrock_5xx": False,
            "finish_ts": t,
        }
        if action != "ADMIT":
            requests.append(event)
            observe(t, admitted=False, tier=tenant["tier"], estimated_tokens=estimated, queue_ms=wait_ms)
            continue

        platform_tpm[minute] += estimated
        tenant_tpm[(a.tenant_id, minute)] += estimated
        tenant_rpm[(a.tenant_id, minute)] += 1
        concurrency[a.tenant_id] += 1
        out = provider.forward(t, a.input_tokens, a.max_tokens)
        slo_met = out.ttft_ms is not None and (out.ttft_ms + wait_ms) <= tenant["ttft_slo_ms"]
        finish = t + out.duration_s
        event.update(
            {
                "ttft_ms": out.ttft_ms,
                "output_tokens": out.output_tokens,
                "slo_met": slo_met,
                "bedrock_429": out.bedrock_429,
                "bedrock_5xx": out.bedrock_5xx,
                "finish_ts": finish,
                "provider_util": round(out.util, 4),
            }
        )
        requests.append(event)
        push(
            finish,
            _COMPLETE,
            {
                "tenant_id": a.tenant_id,
                "tier": tenant["tier"],
                "estimated_tokens": estimated,
                "consumed_tokens": a.input_tokens + out.output_tokens if not (out.bedrock_429 or out.bedrock_5xx) else 0,
                "queue_ms": wait_ms,
                "slo_met": slo_met,
                "ttft_ms": out.ttft_ms,
                "bedrock_429": out.bedrock_429,
                "bedrock_5xx": out.bedrock_5xx,
            },
        )

    requests.sort(key=lambda e: (e["arrival_ts"], e["request_id"]))
    phase = [
        {**row, "headroom_tpm_hidden": provider.headroom(row["t"])}
        for row in workload.phase_trace(step_s=window_s)
    ]
    return SimResult(requests=requests, decisions=decisions, capacity_trace=trace, phase_trace=phase)
