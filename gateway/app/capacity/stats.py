"""Per-control-window observations, built only from gateway-visible signals."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from app.capacity.defaults import TIERS, TTFT_BUCKETS_MS


def ttft_bucket_index(ttft_ms: float) -> int:
    for idx, upper in enumerate(TTFT_BUCKETS_MS):
        if ttft_ms <= upper:
            return idx
    return len(TTFT_BUCKETS_MS)


@dataclass
class WindowStats:
    """Counts for one control window.

    offered   = admitted + rejected (one per request decision)
    forwarded = admitted (requests sent to Bedrock)
    Provider 429/5xx rates are per forwarded request, since only forwarded
    requests can see them.
    """

    window_s: float = 15.0
    admitted: int = 0
    rejected: int = 0
    slo_ok: int = 0
    slo_fail: int = 0
    r429: int = 0
    r5xx: int = 0
    offered_tokens: int = 0
    admitted_tokens: int = 0
    consumed_tokens: int = 0
    queue_ms_sum: float = 0.0
    queue_ms_max: float = 0.0
    tier_offered: dict[str, int] = field(default_factory=lambda: {t: 0 for t in TIERS})
    tier_admitted: dict[str, int] = field(default_factory=lambda: {t: 0 for t in TIERS})
    tier_slo_ok: dict[str, int] = field(default_factory=lambda: {t: 0 for t in TIERS})
    ttft_hist: list[int] = field(default_factory=lambda: [0] * (len(TTFT_BUCKETS_MS) + 1))

    # -- recording ---------------------------------------------------------
    def record(
        self,
        *,
        admitted: bool,
        tier: str | None = None,
        estimated_tokens: int = 0,
        consumed_tokens: int = 0,
        queue_ms: float = 0.0,
        slo_met: bool | None = None,
        ttft_ms: float | None = None,
        bedrock_429: bool = False,
        bedrock_5xx: bool = False,
    ) -> None:
        tier = tier if tier in TIERS else None
        self.offered_tokens += int(estimated_tokens)
        if tier:
            self.tier_offered[tier] += 1
        self.queue_ms_sum += float(queue_ms)
        self.queue_ms_max = max(self.queue_ms_max, float(queue_ms))
        if not admitted:
            self.rejected += 1
            return
        self.admitted += 1
        self.admitted_tokens += int(estimated_tokens)
        self.consumed_tokens += int(consumed_tokens)
        if tier:
            self.tier_admitted[tier] += 1
        if slo_met is True:
            self.slo_ok += 1
            if tier:
                self.tier_slo_ok[tier] += 1
        elif slo_met is False:
            self.slo_fail += 1
        if ttft_ms is not None:
            self.ttft_hist[ttft_bucket_index(float(ttft_ms))] += 1
        if bedrock_429:
            self.r429 += 1
        if bedrock_5xx:
            self.r5xx += 1

    # -- derived -----------------------------------------------------------
    @property
    def offered(self) -> int:
        return self.admitted + self.rejected

    @property
    def admission_rate(self) -> float:
        return self.admitted / self.offered if self.offered else 0.0

    @property
    def reject_rate(self) -> float:
        return self.rejected / self.offered if self.offered else 0.0

    @property
    def rate_429(self) -> float:
        return self.r429 / self.admitted if self.admitted else 0.0

    @property
    def rate_5xx(self) -> float:
        return self.r5xx / self.admitted if self.admitted else 0.0

    @property
    def conditional_slo(self) -> float:
        return self.slo_ok / self.admitted if self.admitted else 0.0

    @property
    def slo_violation_rate(self) -> float:
        return 1.0 - self.conditional_slo if self.admitted else 0.0

    @property
    def effective_goodput(self) -> float:
        return self.slo_ok / self.offered if self.offered else 0.0

    @property
    def offered_tpm(self) -> float:
        return self.offered_tokens * 60.0 / self.window_s if self.window_s > 0 else 0.0

    @property
    def admitted_tpm(self) -> float:
        return self.admitted_tokens * 60.0 / self.window_s if self.window_s > 0 else 0.0

    @property
    def consumed_tpm(self) -> float:
        return self.consumed_tokens * 60.0 / self.window_s if self.window_s > 0 else 0.0

    @property
    def queue_ms_mean(self) -> float:
        return self.queue_ms_sum / self.offered if self.offered else 0.0

    def tier_fraction(self, tier: str) -> float:
        total = sum(self.tier_offered.values())
        return self.tier_offered.get(tier, 0) / total if total else 0.0

    def ttft_quantile(self, q: float) -> float | None:
        """Upper bound of the histogram bucket that holds quantile q."""
        total = sum(self.ttft_hist)
        if total == 0:
            return None
        target = max(1, math.ceil(q * total))
        running = 0
        for idx, count in enumerate(self.ttft_hist):
            running += count
            if running >= target:
                if idx < len(TTFT_BUCKETS_MS):
                    return TTFT_BUCKETS_MS[idx]
                return TTFT_BUCKETS_MS[-1] * 2
        return TTFT_BUCKETS_MS[-1] * 2

    def to_dict(self) -> dict:
        out = asdict(self)
        out.update(
            {
                "offered": self.offered,
                "admission_rate": self.admission_rate,
                "reject_rate": self.reject_rate,
                "rate_429": self.rate_429,
                "rate_5xx": self.rate_5xx,
                "conditional_slo": self.conditional_slo,
                "effective_goodput": self.effective_goodput,
                "offered_tpm": self.offered_tpm,
                "consumed_tpm": self.consumed_tpm,
                "queue_ms_mean": self.queue_ms_mean,
                "p50_ttft_ms": self.ttft_quantile(0.50),
                "p95_ttft_ms": self.ttft_quantile(0.95),
                "p99_ttft_ms": self.ttft_quantile(0.99),
            }
        )
        return out
