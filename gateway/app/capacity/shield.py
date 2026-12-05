"""Safety shield. Lives outside every learning policy.

The shield sees the learner's proposed action index and the window's
provider signals, and returns the multiplier that is actually applied.
It never touches per-request admission: tenant TPM / concurrency limits and
the SLO/priority bands stay in app.admission and are not reachable from here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.capacity.defaults import (
    ACTION_MULTIPLIERS,
    C0_TPM,
    C_MAX_TPM,
    C_MIN_TPM,
    HOLD_INDEX,
    SHIELD,
)
from app.capacity.stats import WindowStats


@dataclass(frozen=True)
class CapacityBounds:
    c0: float = C0_TPM
    c_min: float = C_MIN_TPM
    c_max: float = C_MAX_TPM

    def __post_init__(self) -> None:
        if not (0 < self.c_min <= self.c0 <= self.c_max):
            raise ValueError(f"need 0 < c_min <= c0 <= c_max, got {self.c_min}, {self.c0}, {self.c_max}")

    def clamp(self, value: float) -> float:
        if value is None or not math.isfinite(value):
            return float(self.c_min)
        return float(min(self.c_max, max(self.c_min, value)))


@dataclass(frozen=True)
class ShieldConfig:
    max_429_rate: float = SHIELD["max_429_rate"]
    max_5xx_rate: float = SHIELD["max_5xx_rate"]
    contract_multiplier: float = SHIELD["contract_multiplier"]
    block_increase_on_any_pressure: bool = bool(SHIELD["block_increase_on_any_pressure"])

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ShieldConfig":
        if not raw:
            return cls()
        cfg = cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})
        if not (0 < cfg.contract_multiplier < 1):
            raise ValueError("contract_multiplier must be in (0, 1)")
        return cfg


@dataclass
class ShieldResult:
    proposed_index: object
    proposed_multiplier: float | None
    applied_multiplier: float
    applied_index: int | None  # None when the multiplier is not in the action set
    overridden: bool
    reason: str | None


class SafetyShield:
    def __init__(self, config: ShieldConfig | None = None) -> None:
        self.config = config or ShieldConfig()

    @staticmethod
    def valid_index(index: object) -> bool:
        return (
            isinstance(index, int)
            and not isinstance(index, bool)
            and 0 <= index < len(ACTION_MULTIPLIERS)
        )

    def apply(self, proposed_index: object, stats: WindowStats) -> ShieldResult:
        cfg = self.config
        pressure = stats.r429 > 0 or stats.r5xx > 0
        hard = stats.rate_429 > cfg.max_429_rate or stats.rate_5xx > cfg.max_5xx_rate

        if not self.valid_index(proposed_index):
            # Fail safe: never increase on unknown output.
            if pressure:
                return ShieldResult(proposed_index, None, cfg.contract_multiplier, None, True, "invalid-action-contract")
            return ShieldResult(proposed_index, None, 1.0, HOLD_INDEX, True, "invalid-action-hold")

        proposed = ACTION_MULTIPLIERS[proposed_index]
        if hard:
            applied = min(proposed, cfg.contract_multiplier)
            index = proposed_index if applied == proposed else None
            reason = "provider-pressure-contract"
            if stats.rate_5xx > cfg.max_5xx_rate and stats.rate_429 <= cfg.max_429_rate:
                reason = "provider-5xx-contract"
            return ShieldResult(proposed_index, proposed, applied, index, applied != proposed, reason)
        if pressure and cfg.block_increase_on_any_pressure and proposed > 1.0:
            return ShieldResult(proposed_index, proposed, 1.0, HOLD_INDEX, True, "no-increase-under-pressure")
        return ShieldResult(proposed_index, proposed, proposed, proposed_index, False, None)
