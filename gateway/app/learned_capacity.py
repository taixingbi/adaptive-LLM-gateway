"""Learning-controller variant of the shared C_hat (policy: bandit-slo).

Reuses AdaptiveCapacity's Redis window counters and C_hat storage, and
replaces only the once-per-window decision with
SafeContextualBanditController (LinUCB + external SafetyShield).

Cross-task safety: exactly one gateway task decides per window, using an
atomic SET NX claim on that window's bucket. The bandit model is stored as
JSON in Redis and loaded/saved around each decision by the claiming task.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Callable

from app.adaptive_capacity import AdaptiveCapacity
from app.capacity.controllers import BanditConfig, SafeContextualBanditController
from app.capacity.reward import RewardWeights
from app.capacity.shield import CapacityBounds, SafetyShield, ShieldConfig
from app.counters import _k

logger = logging.getLogger(__name__)


class LearnedCapacity(AdaptiveCapacity):
    controller_name = "safe_contextual_bandit"

    def __init__(
        self,
        store,
        *,
        c0: int,
        window_s: float = 15.0,
        c_min: int | None = None,
        c_max: int | None = None,
        seed: int = 0,
        bandit_config: BanditConfig | None = None,
        shield_config: ShieldConfig | None = None,
        reward_weights: RewardWeights | None = None,
        on_decision: Callable[[dict], None] | None = None,
    ) -> None:
        super().__init__(store, c0=c0, window_s=window_s, c_min=c_min, c_max=c_max)
        self._state_key = _k("adaptive", "bandit_state")
        self._decision_seq_key = _k("adaptive", "decision_seq")
        self.on_decision = on_decision
        self._emit_base_record = False  # _decide emits the richer record
        self.controller = SafeContextualBanditController(
            CapacityBounds(c0=self.c0, c_min=self.c_min, c_max=self.c_max),
            config=bandit_config,
            shield=SafetyShield(shield_config),
            weights=reward_weights,
            seed=seed,
        )

    # -- shared state ------------------------------------------------------
    def _load(self) -> None:
        raw = self._store.get_raw(self._state_key)
        if raw:
            try:
                self.controller.load_state(json.loads(raw))
                return
            except Exception:  # noqa: BLE001 - corrupt state must not crash admission
                logger.exception("bandit state unreadable; starting a fresh model")
        self.controller.reset(keep_model=False)

    def _save(self) -> None:
        self._store.set_raw(self._state_key, json.dumps(self.controller.to_state()), ttl_s=7 * 86400)

    def export_state(self) -> dict:
        with self._lock:
            self._load()
            return self.controller.to_state()

    def reset(self, c0: int | None = None, *, warm_state: dict | None = None) -> int:
        """C_hat <- C0. Model is fresh unless a warm-start state is supplied."""
        capacity = super().reset(c0)
        with self._lock:
            if c0 is not None:
                self.controller.bounds = CapacityBounds(c0=self.c0, c_min=self.c_min, c_max=self.c_max)
            if warm_state:
                self.controller.load_state(warm_state)
                self.controller.reset(keep_model=True)
            else:
                self.controller.reset(keep_model=False)
            self._save()
        return capacity

    # -- decision hooks ----------------------------------------------------
    def _claim_window(self, now: float) -> bool:
        bucket = self._window_bucket(now)
        return bool(
            self._store.set_raw_nx(_k("adaptive", "claim", str(bucket)), "1", ttl_s=max(int(self.window_s * 4), 120))
        )

    def _decide(self, capacity: float, stats: dict[str, int], bucket: int) -> tuple[float, str] | None:
        del stats, bucket
        # Learning uses the last *complete* window, never a partial one.
        window = self.window_stats_full(self._window_bucket(time.time()) - 1)
        self._load()
        decision = self.controller.step(capacity, window)
        self._save()
        record = decision.to_dict()
        record.update(
            {
                "record_type": "controller",
                "ts": time.time(),
                "window_bucket": self._window_bucket(time.time()) - 1,
                "decision_seq": self._store.incrby(self._decision_seq_key, 1, 7 * 86400),
            }
        )
        if decision.shield_override:
            logger.warning(
                "safety-shield override reason=%s proposed=%s applied=%s capacity=%.0f->%.0f",
                decision.shield_reason,
                decision.proposed_multiplier,
                decision.applied_multiplier,
                decision.capacity_before,
                decision.capacity_after,
            )
        if self.on_decision is not None:
            try:
                self.on_decision(record)
            except Exception:  # noqa: BLE001 - logging must not break admission
                logger.exception("controller decision log failed")
        return decision.capacity_after, decision.action
