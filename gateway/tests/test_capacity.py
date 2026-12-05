"""Global capacity controllers: rule-based, safe bandit, shield, reward."""

from __future__ import annotations

import json
import math
import random

import pytest
from botocore.exceptions import ClientError

from app.adaptive_capacity import AdaptiveCapacity
from app.admission.base import get_policy
from app.bedrock import converse_stream, is_daily_quota_error
from app.capacity.bandit import FEATURE_NAMES, LinUCB, build_features
from app.capacity.controllers import (
    RuleBasedController,
    SafeContextualBanditController,
    StaticController,
    rule_based_step,
)
from app.capacity.defaults import ACTION_MULTIPLIERS, C0_TPM, C_MAX_TPM, C_MIN_TPM, HOLD_INDEX
from app.capacity.reward import RewardWeights, compute_reward
from app.capacity.shield import CapacityBounds, SafetyShield, ShieldConfig
from app.capacity.stats import WindowStats
from app.counters import MemoryCounters, _k
from app.learned_capacity import LearnedCapacity
from tests.helpers import ctx

BOUNDS = CapacityBounds(c0=C0_TPM, c_min=C_MIN_TPM, c_max=C_MAX_TPM)


def _stats(*, admitted=100, rejected=0, r429=0, r5xx=0, slo_ok=None, ttft=400.0, tokens=500, tier="P2") -> WindowStats:
    s = WindowStats(window_s=15.0)
    slo_ok = admitted if slo_ok is None else slo_ok
    for i in range(admitted):
        s.record(
            admitted=True,
            tier=tier,
            estimated_tokens=tokens,
            consumed_tokens=tokens,
            slo_met=i < slo_ok,
            ttft_ms=ttft,
            bedrock_429=i < r429,
            bedrock_5xx=r429 <= i < r429 + r5xx,
        )
    for _ in range(rejected):
        s.record(admitted=False, tier=tier, estimated_tokens=tokens)
    return s


class FixedProposal:
    """Stand-in model that always proposes one index (or garbage)."""

    def __init__(self, index):
        self.index = index

    def select(self, x):
        return self.index, [0.0] * len(ACTION_MULTIPLIERS)

    def update(self, *a, **k):
        pass


_REAL = object()


def _bandit(index=_REAL, seed=0) -> SafeContextualBanditController:
    ctl = SafeContextualBanditController(BOUNDS, seed=seed)
    if index is not _REAL:
        ctl.model = FixedProposal(index)
    return ctl


# -- rule-based: pure function == gateway path ----------------------------
def test_rule_based_multiplicative_steps() -> None:
    up = rule_based_step(100_000, offered=10, rejects=0, r429=0, r5xx=0, c_min=50_000, c_max=2_000_000)
    down = rule_based_step(100_000, offered=10, rejects=0, r429=1, r5xx=0, c_min=50_000, c_max=2_000_000)
    assert up == (pytest.approx(115_000), "increase")
    assert down == (pytest.approx(70_000), "decrease")
    assert rule_based_step(100_000, offered=0, rejects=0, r429=0, r5xx=0, c_min=1, c_max=10**7) is None


def test_rule_based_clamps_to_bounds() -> None:
    assert rule_based_step(1_900_000, offered=1, rejects=0, r429=0, r5xx=0, c_min=50_000, c_max=2_000_000)[0] == 2_000_000
    assert rule_based_step(60_000, offered=1, rejects=0, r429=0, r5xx=1, c_min=50_000, c_max=2_000_000)[0] == 50_000


def test_rule_based_controller_matches_gateway_adaptive_capacity() -> None:
    """Simulator controller and Redis-backed gateway controller agree step by step."""
    rng = random.Random(3)
    store = MemoryCounters()
    gw = AdaptiveCapacity(store, c0=100_000, window_s=0.05, c_min=50_000, c_max=2_000_000)
    sim = RuleBasedController(BOUNDS)
    cap_sim = 100_000.0
    for _ in range(40):
        admits, rejects, r429 = rng.randint(0, 20), rng.randint(0, 10), int(rng.random() < 0.2)
        stats = {"admits": admits, "rejects": rejects, "fails": 0, "r429": r429, "r5xx": 0, "offered": admits + rejects}
        cap_gw = float(store.get_raw(_k("adaptive", "capacity")))
        out = gw._decide(cap_gw, stats, 0)
        s = WindowStats()
        s.admitted, s.rejected, s.r429 = admits, rejects, r429
        d = sim.step(cap_sim, s)
        if out is None:
            assert d is None
            continue
        gw._write_capacity(out[0])
        # The gateway persists C_hat as an integer; the simulator does the same.
        cap_sim = float(int(d.capacity_after))
        assert int(out[0]) == int(cap_sim)
        assert out[1] == d.action


def test_static_controller_never_moves() -> None:
    ctl = StaticController(2_000_000, name="static_cmax")
    assert ctl.reset() == 2_000_000
    assert ctl.step(2_000_000, _stats(r429=50)).capacity_after == 2_000_000


# -- shield ---------------------------------------------------------------
def test_shield_overrides_increase_on_provider_pressure() -> None:
    ctl = _bandit(index=ACTION_MULTIPLIERS.index(1.30))
    d = ctl.step(400_000, _stats(admitted=100, r429=10))
    assert d.shield_override and d.source == "shield"
    assert d.applied_multiplier == pytest.approx(0.7)
    assert d.capacity_after == pytest.approx(280_000)
    assert d.shield_reason == "provider-pressure-contract"


def test_shield_keeps_stronger_policy_decrease() -> None:
    ctl = _bandit(index=ACTION_MULTIPLIERS.index(0.60))
    d = ctl.step(400_000, _stats(admitted=100, r429=10))
    assert not d.shield_override
    assert d.applied_multiplier == pytest.approx(0.60)


def test_shield_blocks_increase_under_small_pressure() -> None:
    ctl = _bandit(index=ACTION_MULTIPLIERS.index(1.15))
    d = ctl.step(400_000, _stats(admitted=1000, r429=1))  # 0.1% < 1% threshold
    assert d.shield_override and d.shield_reason == "no-increase-under-pressure"
    assert d.capacity_after == 400_000


def test_shield_5xx_contracts() -> None:
    ctl = _bandit(index=ACTION_MULTIPLIERS.index(1.05))
    d = ctl.step(400_000, _stats(admitted=100, r5xx=10))
    assert d.shield_reason == "provider-5xx-contract"
    assert d.capacity_after == pytest.approx(280_000)


def test_shield_passes_through_when_healthy() -> None:
    ctl = _bandit(index=ACTION_MULTIPLIERS.index(1.30))
    d = ctl.step(100_000, _stats())
    assert not d.shield_override and d.source == "bandit"
    assert d.capacity_after == pytest.approx(130_000)


@pytest.mark.parametrize("bad", [None, -1, 7, 99, 1.5, "x0.6", True, float("nan")])
def test_invalid_action_fails_safe_to_hold(bad) -> None:
    ctl = _bandit(index=bad)
    d = ctl.step(400_000, _stats())
    assert d.source == "failsafe" and d.shield_override
    assert d.capacity_after == 400_000


def test_invalid_action_under_pressure_decreases() -> None:
    ctl = _bandit(index=None)
    d = ctl.step(400_000, _stats(r429=1, admitted=1000))
    assert d.source == "failsafe"
    assert d.capacity_after < 400_000


def test_policy_exception_fails_safe() -> None:
    class Boom(FixedProposal):
        def select(self, x):
            raise RuntimeError("model blew up")

    ctl = _bandit()
    ctl.model = Boom(0)
    d = ctl.step(400_000, _stats())
    assert d.source == "failsafe" and d.capacity_after == 400_000


# -- clamping / bounds ----------------------------------------------------
@pytest.mark.parametrize("index", range(len(ACTION_MULTIPLIERS)))
@pytest.mark.parametrize("capacity", [C_MIN_TPM, 60_000, C0_TPM, 1_900_000, C_MAX_TPM])
def test_every_action_stays_within_bounds(index, capacity) -> None:
    d = _bandit(index=index).step(capacity, _stats())
    assert C_MIN_TPM <= d.capacity_after <= C_MAX_TPM
    # No jump larger than the action set allows.
    assert d.capacity_after <= capacity * max(ACTION_MULTIPLIERS) + 1e-6
    assert d.capacity_after >= min(capacity * min(ACTION_MULTIPLIERS), C_MIN_TPM) - 1e-6


def test_bounds_clamp_rejects_non_finite() -> None:
    assert BOUNDS.clamp(float("inf")) == C_MIN_TPM
    assert BOUNDS.clamp(float("nan")) == C_MIN_TPM
    assert BOUNDS.clamp(10**9) == C_MAX_TPM
    with pytest.raises(ValueError):
        CapacityBounds(c0=10, c_min=20, c_max=30)


def test_random_walk_never_leaves_bounds() -> None:
    rng = random.Random(11)
    ctl = SafeContextualBanditController(BOUNDS, seed=5)
    cap = ctl.reset()
    for _ in range(300):
        s = _stats(admitted=rng.randint(5, 80), rejected=rng.randint(0, 40), r429=rng.randint(0, 3))
        cap = ctl.step(cap, s).capacity_after
        assert C_MIN_TPM <= cap <= C_MAX_TPM


# -- reset / learning ----------------------------------------------------
def test_bandit_reset_returns_c0_and_fresh_model() -> None:
    ctl = SafeContextualBanditController(BOUNDS, seed=1)
    cap = ctl.reset()
    for _ in range(5):
        cap = ctl.step(cap, _stats()).capacity_after
    assert sum(ctl.model.counts) > 0
    assert ctl.reset() == C0_TPM
    assert sum(ctl.model.counts) == 0


def test_bandit_warm_reset_keeps_model() -> None:
    ctl = SafeContextualBanditController(BOUNDS, seed=1)
    cap = ctl.reset()
    for _ in range(5):
        cap = ctl.step(cap, _stats()).capacity_after
    n = sum(ctl.model.counts)
    assert ctl.reset(keep_model=True) == C0_TPM
    assert sum(ctl.model.counts) == n


def test_bandit_credits_previous_action_only_when_not_overridden() -> None:
    ctl = SafeContextualBanditController(BOUNDS, seed=0)
    d1 = ctl.step(100_000, _stats())
    assert not d1.learned_from_previous
    d2 = ctl.step(d1.capacity_after, _stats())
    assert d2.learned_from_previous
    # Shield override: the next step must not credit the overridden action.
    ctl.model = FixedProposal(ACTION_MULTIPLIERS.index(1.30))
    d3 = ctl.step(d2.capacity_after, _stats(r429=20))
    assert d3.shield_override
    ctl.model = LinUCB(len(ACTION_MULTIPLIERS), len(FEATURE_NAMES), alpha=0.5, ridge_lambda=1.0, seed=0)
    d4 = ctl.step(d3.capacity_after, _stats())
    assert not d4.learned_from_previous


def test_bandit_idle_window_holds() -> None:
    ctl = SafeContextualBanditController(BOUNDS, seed=0)
    d = ctl.step(300_000, WindowStats())
    assert d.source == "idle" and d.capacity_after == 300_000


def test_linucb_learns_best_arm() -> None:
    model = LinUCB(3, 2, alpha=0.1, ridge_lambda=1.0, seed=0)
    x = [1.0, 0.5]
    for _ in range(200):
        a, _ = model.select(x)
        model.update(a, x, [0.1, 0.9, 0.3][a])
    assert model.select(x)[0] == 1


def test_bandit_state_roundtrip_is_deterministic() -> None:
    a = SafeContextualBanditController(BOUNDS, seed=9)
    cap = a.reset()
    for _ in range(6):
        cap = a.step(cap, _stats()).capacity_after
    b = SafeContextualBanditController(BOUNDS, seed=123)
    b.load_state(json.loads(json.dumps(a.to_state())))
    s = _stats(rejected=30)
    assert a.step(cap, s).capacity_after == b.step(cap, s).capacity_after


def test_features_are_finite_and_named() -> None:
    x = build_features(_stats(rejected=50), 100_000, c0=C0_TPM, c_max=C_MAX_TPM, prev_offered_tpm=None)
    assert len(x) == len(FEATURE_NAMES)
    assert all(math.isfinite(v) for v in x)
    assert build_features(WindowStats(), 100_000, c0=C0_TPM, c_max=C_MAX_TPM, prev_offered_tpm=0.0)[0] == 1.0


# -- reward ---------------------------------------------------------------
def test_reward_components_and_total() -> None:
    s = _stats(admitted=80, rejected=20, r429=8, slo_ok=60, ttft=1000.0)
    r = compute_reward(s, RewardWeights())
    assert r["effective_slo_goodput"] == pytest.approx(60 / 100)
    assert r["provider_429_rate"] == pytest.approx(8 / 80)
    assert r["slo_violation_rate"] == pytest.approx(20 / 80)
    assert r["reject_rate"] == pytest.approx(0.2)
    assert r["normalized_p99_ttft"] == pytest.approx(1000 / 5000)
    expected = 1.0 * 0.6 - 2.0 * 0.1 - 0 - 0.5 * 0.25 - 0.2 * 0.2 - 0.1 * 0.2
    assert r["total"] == pytest.approx(expected)
    terms = [k for k in r if k.startswith("term_")]
    assert r["total"] == pytest.approx(sum(r[k] for k in terms))


def test_reward_none_without_traffic() -> None:
    assert compute_reward(WindowStats()) is None


def test_reward_weights_reject_unknown_keys() -> None:
    with pytest.raises(ValueError):
        RewardWeights.from_dict({"goodput": 1, "bonus": 5})


# -- provider pressure / logging -----------------------------------------
def test_provider_pressure_counted_per_forwarded_request() -> None:
    s = _stats(admitted=50, rejected=50, r429=5, r5xx=1)
    assert s.r429 == 5 and s.r5xx == 1
    assert s.rate_429 == pytest.approx(0.1)
    assert s.rate_5xx == pytest.approx(0.02)


def test_learned_capacity_logs_every_decision_and_shield() -> None:
    store = MemoryCounters()
    records: list[dict] = []
    ctl = LearnedCapacity(store, c0=100_000, window_s=0.05, c_min=50_000, c_max=2_000_000, seed=0, on_decision=records.append)
    assert ctl.reset() == 100_000
    ctl.controller.model = FixedProposal(ACTION_MULTIPLIERS.index(1.30))

    import time as _t

    bucket = ctl._window_bucket(_t.time())
    for _ in range(20):
        for name in ("admits", "bedrock_429"):
            store.incrby(ctl._win_key(bucket - 1, name), 1, 60)
    ctl._decide(100_000, {}, bucket)
    assert records and records[-1]["record_type"] == "controller"
    rec = records[-1]
    assert rec["shield_override"] is True
    assert rec["stats"]["r429"] == 20
    assert rec["reward"]["provider_429_rate"] == pytest.approx(1.0)
    assert rec["capacity_after"] == pytest.approx(70_000)


def test_learned_capacity_one_decider_per_window() -> None:
    store = MemoryCounters()
    a = LearnedCapacity(store, c0=100_000, window_s=60.0)
    b = LearnedCapacity(store, c0=100_000, window_s=60.0)
    now = 1_000_000.0
    assert a._claim_window(now) is True
    assert b._claim_window(now) is False


def test_learned_capacity_warm_reset_restarts_at_c0() -> None:
    store = MemoryCounters()
    ctl = LearnedCapacity(store, c0=100_000, window_s=60.0, seed=2)
    trained = SafeContextualBanditController(BOUNDS, seed=2)
    cap = trained.reset()
    for _ in range(4):
        cap = trained.step(cap, _stats()).capacity_after
    assert ctl.reset(warm_state=trained.to_state()) == 100_000
    assert sum(ctl.export_state()["model"]["counts"]) == sum(trained.model.counts)
    assert ctl.current_budget() == 100_000


def test_rule_based_gateway_emits_decision_records() -> None:
    store = MemoryCounters()
    records: list[dict] = []
    ctl = AdaptiveCapacity(store, c0=100_000, window_s=0.05, c_min=50_000, c_max=2_000_000)
    ctl.on_decision = records.append
    for _ in range(10):
        ctl.observe(admitted=True, slo_met=True, bedrock_429=False, tier="P1", estimated_tokens=564)
    ctl._store.set_raw(ctl._updated_key, "0", ttl_s=60)
    ctl.current_budget()
    assert records and records[-1]["controller"] == "rule_based_adaptive"
    assert records[-1]["capacity_after"] > 100_000


# -- admission is never bypassed -----------------------------------------
@pytest.mark.parametrize("name", ["bandit-slo", "adaptive-slo", "slo-aware"])
def test_capacity_cannot_bypass_tenant_quota_or_concurrency(name) -> None:
    policy = get_policy(name)
    over_quota = policy.decide(ctx(platform_tpm_budget=C_MAX_TPM, tenant_tpm_used=9_800, tenant_tpm_limit=10_000))
    over_conc = policy.decide(ctx(platform_tpm_budget=C_MAX_TPM, tenant_concurrency=10, tenant_max_concurrency=10))
    assert over_quota.action == "QUEUE" and "tenant-over-quota" in over_quota.reason
    assert over_conc.action == "QUEUE" and "tenant-concurrency" in over_conc.reason


def test_bandit_policy_matches_slo_aware_decisions() -> None:
    bandit, base = get_policy("bandit-slo"), get_policy("slo-aware")
    rng = random.Random(0)
    for _ in range(500):
        c = ctx(
            tier=rng.choice(["P1", "P2", "P3"]),
            platform_tpm_used=rng.randint(0, 150_000),
            platform_tpm_budget=100_000,
            wait_ms=rng.uniform(0, 3000),
            tenant_tpm_used=rng.randint(0, 12_000),
            tenant_concurrency=rng.randint(0, 12),
        )
        a, b = bandit.decide(c), base.decide(c)
        assert a.action == b.action
        assert a.reason.removeprefix("bandit-") == b.reason.removeprefix("slo-")


# -- Bedrock daily quota detection ---------------------------------------
class _ThrottleClient:
    def __init__(self, message: str) -> None:
        self.message = message

    def converse_stream(self, **kwargs):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": self.message}}, "ConverseStream")


def test_daily_quota_flagged_as_429_and_daily() -> None:
    r = converse_stream(
        _ThrottleClient("Too many tokens per day, please wait before trying again."),
        model_id="us.amazon.nova-micro-v1:0",
        messages=[],
        max_tokens=8,
        start_ts=0.0,
    )
    assert r.bedrock_429 and r.daily_quota_exhausted and r.error_code == "ThrottlingException"


def test_transient_throttle_is_not_daily() -> None:
    r = converse_stream(_ThrottleClient("Too many requests"), model_id="m", messages=[], max_tokens=8, start_ts=0.0)
    assert r.bedrock_429 and not r.daily_quota_exhausted
    assert is_daily_quota_error("Too many tokens per day") and not is_daily_quota_error(None)


def test_hold_index_is_one() -> None:
    assert ACTION_MULTIPLIERS[HOLD_INDEX] == 1.0
    assert SafetyShield(ShieldConfig()).valid_index(HOLD_INDEX)
