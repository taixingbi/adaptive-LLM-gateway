"""Interpretable per-window reward. Every component is logged separately."""

from __future__ import annotations

from dataclasses import dataclass

from app.capacity.defaults import REWARD_WEIGHTS, TAIL_CLIP, TAIL_REF_MS
from app.capacity.stats import WindowStats


@dataclass(frozen=True)
class RewardWeights:
    goodput: float = REWARD_WEIGHTS["goodput"]
    r429: float = REWARD_WEIGHTS["r429"]
    r5xx: float = REWARD_WEIGHTS["r5xx"]
    slo: float = REWARD_WEIGHTS["slo"]
    tail: float = REWARD_WEIGHTS["tail"]
    reject: float = REWARD_WEIGHTS["reject"]
    tail_ref_ms: float = TAIL_REF_MS
    tail_clip: float = TAIL_CLIP

    @classmethod
    def from_dict(cls, raw: dict | None) -> "RewardWeights":
        if not raw:
            return cls()
        known = {k: float(v) for k, v in raw.items() if k in cls.__dataclass_fields__}
        unknown = set(raw) - set(known)
        if unknown:
            raise ValueError(f"unknown reward weight(s): {sorted(unknown)}")
        return cls(**known)


def compute_reward(stats: WindowStats, weights: RewardWeights | None = None) -> dict | None:
    """Return components and total, or None when the window had no traffic.

    reward = + w_goodput * effective_slo_goodput
             - w_429     * provider_429_rate
             - w_5xx     * provider_5xx_rate
             - w_slo     * slo_violation_rate
             - w_tail    * normalized_p99_ttft
             - w_reject  * reject_rate
    """
    w = weights or RewardWeights()
    if stats.offered == 0:
        return None
    p99 = stats.ttft_quantile(0.99)
    tail = 0.0 if p99 is None else min(p99 / w.tail_ref_ms, w.tail_clip)
    comp = {
        "effective_slo_goodput": stats.effective_goodput,
        "provider_429_rate": stats.rate_429,
        "provider_5xx_rate": stats.rate_5xx,
        "slo_violation_rate": stats.slo_violation_rate,
        "normalized_p99_ttft": tail,
        "reject_rate": stats.reject_rate,
    }
    terms = {
        "term_goodput": w.goodput * comp["effective_slo_goodput"],
        "term_429": -w.r429 * comp["provider_429_rate"],
        "term_5xx": -w.r5xx * comp["provider_5xx_rate"],
        "term_slo": -w.slo * comp["slo_violation_rate"],
        "term_tail": -w.tail * comp["normalized_p99_ttft"],
        "term_reject": -w.reject * comp["reject_rate"],
    }
    return {**comp, **terms, "total": sum(terms.values())}
