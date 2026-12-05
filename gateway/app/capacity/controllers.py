"""Global capacity controllers: one decision per control window.

All controllers only choose the platform budget C_hat. Per-request admission
(tenant quotas, concurrency, SLO slack, priority bands) is unchanged and lives
in app.admission. Every controller returns a ControlDecision for logging.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Protocol

from app.capacity.bandit import FEATURE_NAMES, LinUCB, build_features
from app.capacity.defaults import ACTION_MULTIPLIERS, BANDIT, HOLD_INDEX, RULE_ALPHA, RULE_BETA
from app.capacity.reward import RewardWeights, compute_reward
from app.capacity.shield import CapacityBounds, SafetyShield, ShieldConfig
from app.capacity.stats import WindowStats


@dataclass
class ControlDecision:
    controller: str
    capacity_before: float
    capacity_after: float
    action: str
    applied_multiplier: float | None
    source: str  # static | rule | bandit | shield | failsafe | idle
    proposed_index: object = None
    proposed_multiplier: float | None = None
    shield_override: bool = False
    shield_reason: str | None = None
    clamped: bool = False
    reward: dict | None = None
    learned_from_previous: bool = False
    features: list[float] | None = None
    scores: list[float] | None = None
    stats: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class CapacityController(Protocol):
    name: str

    def reset(self) -> float: ...

    def step(self, capacity: float, stats: WindowStats) -> ControlDecision | None: ...


# ---------------------------------------------------------------------------
# Static budget
# ---------------------------------------------------------------------------
class StaticController:
    """Fixed budget. step() always returns the configured value."""

    def __init__(self, budget: float, name: str = "static") -> None:
        self.budget = float(budget)
        self.name = name

    def reset(self) -> float:
        return self.budget

    def step(self, capacity: float, stats: WindowStats) -> ControlDecision:
        return ControlDecision(
            controller=self.name,
            capacity_before=capacity,
            capacity_after=self.budget,
            action="hold",
            applied_multiplier=1.0,
            source="static",
            reward=compute_reward(stats),
            stats=stats.to_dict(),
        )


# ---------------------------------------------------------------------------
# Rule-based multiplicative increase / decrease (original paper controller)
# ---------------------------------------------------------------------------
def rule_based_step(
    capacity: float,
    *,
    offered: int,
    rejects: int,
    r429: int,
    r5xx: int,
    alpha: float = RULE_ALPHA,
    beta: float = RULE_BETA,
    c_min: float,
    c_max: float,
) -> tuple[float, str] | None:
    """Exactly the original adaptive-slo update. None means 'no update'.

    healthy window          -> C <- min(Cmax, (1 + alpha) * C)
    provider 429 or 5xx     -> C <- max(Cmin, beta * C)
    per-request SLO misses do not shrink C.
    """
    if offered == 0 and r429 == 0 and r5xx == 0:
        return None
    reject_rate = (rejects / offered) if offered > 0 else 0.0
    if r429 > 0 or r5xx > 0:
        return max(c_min, capacity * beta), "decrease"
    if offered > 0:
        action = "increase-demand" if rejects >= 5 and reject_rate >= 0.2 else "increase"
        return min(c_max, capacity * (1.0 + alpha)), action
    return capacity, "hold"


class RuleBasedController:
    name = "rule_based_adaptive"

    def __init__(self, bounds: CapacityBounds | None = None, *, alpha: float = RULE_ALPHA, beta: float = RULE_BETA) -> None:
        self.bounds = bounds or CapacityBounds()
        self.alpha = alpha
        self.beta = beta

    def reset(self) -> float:
        return float(self.bounds.c0)

    def step(self, capacity: float, stats: WindowStats) -> ControlDecision | None:
        out = rule_based_step(
            capacity,
            offered=stats.offered,
            rejects=stats.rejected,
            r429=stats.r429,
            r5xx=stats.r5xx,
            alpha=self.alpha,
            beta=self.beta,
            c_min=self.bounds.c_min,
            c_max=self.bounds.c_max,
        )
        if out is None:
            return None
        next_c, action = out
        return ControlDecision(
            controller=self.name,
            capacity_before=capacity,
            capacity_after=next_c,
            action=action,
            applied_multiplier=next_c / capacity if capacity else None,
            source="rule",
            reward=compute_reward(stats),
            stats=stats.to_dict(),
        )


# ---------------------------------------------------------------------------
# Safe contextual bandit
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BanditConfig:
    ucb_alpha: float = BANDIT["ucb_alpha"]
    ridge_lambda: float = BANDIT["ridge_lambda"]
    min_offered_for_update: int = int(BANDIT["min_offered_for_update"])

    @classmethod
    def from_dict(cls, raw: dict | None) -> "BanditConfig":
        if not raw:
            return cls()
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


def _action_name(multiplier: float) -> str:
    if multiplier == 1.0:
        return "hold"
    return f"x{multiplier:.2f}"


class SafeContextualBanditController:
    """LinUCB over ACTION_MULTIPLIERS, wrapped by an external SafetyShield.

    Timing: the reward of window t evaluates the action chosen at the end of
    window t-1. At each step the controller (1) scores window t, (2) credits
    that reward to the previous (context, executed action) pair, (3) proposes
    a new action from window t's context, (4) passes it through the shield,
    (5) clamps to [Cmin, Cmax].

    Only actions the shield left unchanged are credited, so the learner is
    never trained on a multiplier it did not choose.
    """

    name = "safe_contextual_bandit"

    def __init__(
        self,
        bounds: CapacityBounds | None = None,
        *,
        config: BanditConfig | None = None,
        shield: SafetyShield | None = None,
        weights: RewardWeights | None = None,
        seed: int = 0,
        model: LinUCB | None = None,
    ) -> None:
        self.bounds = bounds or CapacityBounds()
        self.config = config or BanditConfig()
        self.shield = shield or SafetyShield(ShieldConfig())
        self.weights = weights or RewardWeights()
        self.seed = int(seed)
        self.model = model or LinUCB(
            len(ACTION_MULTIPLIERS),
            len(FEATURE_NAMES),
            alpha=self.config.ucb_alpha,
            ridge_lambda=self.config.ridge_lambda,
            seed=self.seed,
        )
        self._prev: tuple[list[float], int] | None = None
        self._prev_offered_tpm: float | None = None
        self.learning_enabled = True

    def reset(self, *, keep_model: bool = False) -> float:
        """Episode reset: C_hat <- C0. The model is kept only for warm starts."""
        if not keep_model:
            self.model = LinUCB(
                len(ACTION_MULTIPLIERS),
                len(FEATURE_NAMES),
                alpha=self.config.ucb_alpha,
                ridge_lambda=self.config.ridge_lambda,
                seed=self.seed,
            )
        self._prev = None
        self._prev_offered_tpm = None
        return float(self.bounds.c0)

    def step(self, capacity: float, stats: WindowStats) -> ControlDecision:
        reward = compute_reward(stats, self.weights)
        if stats.offered < self.config.min_offered_for_update and stats.r429 == 0 and stats.r5xx == 0:
            # Not enough signal: hold and drop the pending credit assignment.
            self._prev = None
            self._prev_offered_tpm = stats.offered_tpm if stats.offered else self._prev_offered_tpm
            after = self.bounds.clamp(capacity)
            return ControlDecision(
                controller=self.name,
                capacity_before=capacity,
                capacity_after=after,
                action="hold",
                applied_multiplier=1.0,
                source="idle",
                reward=reward,
                clamped=after != capacity,
                stats=stats.to_dict(),
            )

        learned = False
        if self.learning_enabled and self._prev is not None and reward is not None:
            prev_x, prev_a = self._prev
            self.model.update(prev_a, prev_x, reward["total"])
            learned = True

        x = build_features(
            stats,
            capacity,
            c0=self.bounds.c0,
            c_max=self.bounds.c_max,
            prev_offered_tpm=self._prev_offered_tpm,
        )
        try:
            proposed, scores = self.model.select(x)
        except Exception:  # noqa: BLE001 - any policy failure must fail safe
            proposed, scores = None, None
        result = self.shield.apply(proposed, stats)
        raw_next = capacity * result.applied_multiplier
        next_c = self.bounds.clamp(raw_next)

        self._prev = (x, result.applied_index) if result.applied_index is not None and not result.overridden else None
        self._prev_offered_tpm = stats.offered_tpm
        source = "bandit"
        if result.overridden:
            source = "failsafe" if result.reason and result.reason.startswith("invalid") else "shield"
        return ControlDecision(
            controller=self.name,
            capacity_before=capacity,
            capacity_after=next_c,
            action=_action_name(result.applied_multiplier),
            applied_multiplier=result.applied_multiplier,
            source=source,
            proposed_index=result.proposed_index,
            proposed_multiplier=result.proposed_multiplier,
            shield_override=result.overridden,
            shield_reason=result.reason,
            clamped=abs(next_c - raw_next) > 1e-9,
            reward=reward,
            learned_from_previous=learned,
            features=x,
            scores=scores,
            stats=stats.to_dict(),
        )

    # -- persistence (Redis / warm start) ----------------------------------
    def to_state(self) -> dict:
        return {
            "model": self.model.to_state(),
            "prev": None if self._prev is None else {"x": self._prev[0], "a": self._prev[1]},
            "prev_offered_tpm": self._prev_offered_tpm,
            "learning_enabled": self.learning_enabled,
        }

    def load_state(self, state: dict) -> None:
        self.model = LinUCB.from_state(state["model"])
        if self.model.dim != len(FEATURE_NAMES) or self.model.n_actions != len(ACTION_MULTIPLIERS):
            raise ValueError("bandit state does not match current feature/action layout")
        prev = state.get("prev")
        self._prev = None if not prev else (list(map(float, prev["x"])), int(prev["a"]))
        self._prev_offered_tpm = state.get("prev_offered_tpm")
        self.learning_enabled = bool(state.get("learning_enabled", True))


__all__ = [
    "ACTION_MULTIPLIERS",
    "HOLD_INDEX",
    "BanditConfig",
    "CapacityController",
    "ControlDecision",
    "RuleBasedController",
    "SafeContextualBanditController",
    "StaticController",
    "rule_based_step",
]
