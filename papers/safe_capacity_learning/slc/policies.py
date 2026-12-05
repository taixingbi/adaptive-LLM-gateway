"""Policy specs (experiments/policies/*.yaml) -> capacity controllers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from slc.paths import CONFIG_DIR, POLICY_DIR

from app.capacity.controllers import (  # noqa: E402  (shared gateway code)
    BanditConfig,
    RuleBasedController,
    SafeContextualBanditController,
    StaticController,
)
from app.capacity.reward import RewardWeights  # noqa: E402
from app.capacity.shield import CapacityBounds, SafetyShield, ShieldConfig  # noqa: E402

PRIMARY_POLICIES = ("static_c0", "static_cmax", "rule_based_adaptive", "safe_contextual_bandit")


@dataclass
class PolicySpec:
    name: str
    controller: str  # static | rule_based | bandit
    gateway_policy: str
    platform_tpm_budget: int
    budget: int | None = None
    alpha: float = 0.15
    beta: float = 0.7
    reset_adaptive: bool = False
    warm_start: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def load_policy(name_or_path: str | Path) -> PolicySpec:
    p = Path(name_or_path)
    if not (p.suffix in {".yaml", ".yml"} and p.exists()):
        p = POLICY_DIR / f"{name_or_path}.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if raw["controller"] not in {"static", "rule_based", "bandit"}:
        raise ValueError(f"{p}: unknown controller {raw['controller']!r}")
    return PolicySpec(
        name=raw["name"],
        controller=raw["controller"],
        gateway_policy=raw["gateway_policy"],
        platform_tpm_budget=int(raw["platform_tpm_budget"]),
        budget=None if raw.get("budget") is None else int(raw["budget"]),
        alpha=float(raw.get("alpha", 0.15)),
        beta=float(raw.get("beta", 0.7)),
        reset_adaptive=bool(raw.get("reset_adaptive", False)),
        warm_start=raw.get("warm_start"),
        raw=raw,
    )


def load_yaml(name: str) -> dict:
    return yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8"))


def controller_config() -> dict:
    return load_yaml("controller.yaml")


def reward_weights() -> RewardWeights:
    cfg = load_yaml("reward_weights.yaml")
    return RewardWeights.from_dict(
        {**cfg["weights"], "tail_ref_ms": cfg["tail_ref_ms"], "tail_clip": cfg["tail_clip"]}
    )


def bounds() -> CapacityBounds:
    b = controller_config()["bounds"]
    return CapacityBounds(c0=float(b["c0"]), c_min=float(b["c_min"]), c_max=float(b["c_max"]))


def build_controller(spec: PolicySpec, *, policy_seed: int, warm_state: dict | None = None):
    cfg = controller_config()
    b = bounds()
    if spec.controller == "static":
        return StaticController(float(spec.budget), name=spec.name)
    if spec.controller == "rule_based":
        return RuleBasedController(b, alpha=spec.alpha, beta=spec.beta)
    bandit_cfg = cfg["safe_contextual_bandit"]
    ctl = SafeContextualBanditController(
        b,
        config=BanditConfig.from_dict(bandit_cfg),
        shield=SafetyShield(ShieldConfig.from_dict(cfg["shield"])),
        weights=reward_weights(),
        seed=policy_seed,
    )
    ctl.name = spec.name
    if warm_state is not None:
        ctl.load_state(warm_state)
        ctl.reset(keep_model=True)
    return ctl


def initial_capacity(spec: PolicySpec) -> float:
    if spec.controller == "static":
        return float(spec.budget)
    return float(bounds().c0)
