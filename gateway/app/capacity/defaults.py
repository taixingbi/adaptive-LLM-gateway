"""Pre-declared constants for global capacity controllers.

These values are the single source of truth shipped in the gateway image.
papers/safe_capacity_learning/experiments/configs/*.yaml must mirror them;
a unit test fails if the two drift. Changing any value here after results
exist is a new experiment and must be recorded in EXPERIMENT_PLAN.md.
"""

from __future__ import annotations

# Capacity bounds (tokens per minute). C0 is the synthetic starting budget,
# not the AWS account quota.
C0_TPM = 100_000
C_MIN_TPM = 50_000
C_MAX_TPM = 2_000_000
CONTROL_WINDOW_S = 15.0

# Rule-based multiplicative increase/decrease controller (the original paper
# controller). Both steps are multiplicative; this is not AIMD.
RULE_ALPHA = 0.15  # healthy window: C <- min(Cmax, (1 + alpha) * C)
RULE_BETA = 0.7  # provider 429/5xx: C <- max(Cmin, beta * C)

# Discrete action set for learning controllers: capacity multipliers.
ACTION_MULTIPLIERS: tuple[float, ...] = (0.60, 0.80, 0.90, 1.00, 1.05, 1.15, 1.30)
HOLD_INDEX = ACTION_MULTIPLIERS.index(1.00)

# Reward weights. Pre-declared before any learning-controller result exists.
REWARD_WEIGHTS: dict[str, float] = {
    "goodput": 1.0,
    "r429": 2.0,
    "r5xx": 2.0,
    "slo": 0.5,
    "tail": 0.2,
    "reject": 0.1,
}
# P99 TTFT is normalised by this reference (the loosest tier SLO, P3 = 5 s)
# and clipped to [0, TAIL_CLIP].
TAIL_REF_MS = 5000.0
TAIL_CLIP = 2.0

# Safety shield, outside the learning policy.
SHIELD: dict[str, float] = {
    # Forwarded-request 429 rate above which the shield forces contraction.
    "max_429_rate": 0.01,
    # Forwarded-request 5xx rate above which the shield forces contraction.
    "max_5xx_rate": 0.05,
    # Contraction multiplier applied on override (same as RULE_BETA so the
    # shield is never more aggressive than the baseline's own decrease).
    "contract_multiplier": 0.7,
    # Any provider 429/5xx below the thresholds still blocks increases.
    "block_increase_on_any_pressure": 1.0,
}

# LinUCB contextual bandit.
BANDIT: dict[str, float] = {
    "ucb_alpha": 0.5,
    "ridge_lambda": 1.0,
    "min_offered_for_update": 5,
}

# TTFT histogram bucket upper bounds (ms) used for window percentiles.
TTFT_BUCKETS_MS: tuple[float, ...] = (
    100.0,
    250.0,
    500.0,
    750.0,
    1000.0,
    1500.0,
    2000.0,
    3000.0,
    5000.0,
    10000.0,
    30000.0,
)
TIERS: tuple[str, ...] = ("P1", "P2", "P3")
