"""Shared adaptive platform capacity estimate C_hat for adaptive admission.

Static slo-aware uses a fixed synthetic budget C. On an elastic Bedrock backend
that budget often underestimates available capacity and causes over-shedding.

AdaptiveCapacity holds the shared C_hat (Redis-backed so every gateway task
sees one value), counts per-window observations, and once per control window
asks `_decide()` for the next C_hat. The base class implements the original
rule-based multiplicative increase/decrease controller
(app.capacity.controllers.rule_based_step); app.learned_capacity overrides
`_decide()` for learning controllers. Per-request admission is not touched.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from app.capacity.controllers import rule_based_step
from app.capacity.defaults import TIERS, TTFT_BUCKETS_MS
from app.capacity.stats import WindowStats, ttft_bucket_index
from app.counters import _k

logger = logging.getLogger(__name__)

# Extended per-window counters (all integers). Names are Redis key suffixes.
_BASE_FIELDS = ("admits", "rejects", "slo_fail", "slo_ok", "bedrock_429", "bedrock_5xx")
_EXT_FIELDS = (
    ("offered_tokens", "admitted_tokens", "consumed_tokens", "queue_ms_sum")
    + tuple(f"offered_{t}" for t in TIERS)
    + tuple(f"admitted_{t}" for t in TIERS)
    + tuple(f"slo_ok_{t}" for t in TIERS)
    + tuple(f"ttft_b{i}" for i in range(len(TTFT_BUCKETS_MS) + 1))
)
WINDOW_FIELDS = _BASE_FIELDS + _EXT_FIELDS


@dataclass
class AdaptiveSnapshot:
    capacity: int
    window_admits: int
    window_rejects: int
    window_slo_fail: int
    window_bedrock_429: int
    window_bedrock_5xx: int
    last_action: str
    window_s: float


class AdaptiveCapacity:
    """Shared C_hat with the rule-based multiplicative increase/decrease rule."""

    controller_name = "rule_based_adaptive"

    def __init__(
        self,
        store,
        *,
        c0: int,
        alpha: float = 0.15,
        beta: float = 0.7,
        window_s: float = 15.0,
        c_min: int | None = None,
        c_max: int | None = None,
        slo_fail_threshold: float = 0.25,
    ) -> None:
        self._store = store
        self.c0 = max(int(c0), 1)
        self.alpha = float(alpha)
        self.beta = float(beta)
        self.window_s = float(window_s)
        self.c_min = int(c_min if c_min is not None else max(self.c0 // 2, 1))
        self.c_max = int(c_max if c_max is not None else self.c0 * 20)
        self.slo_fail_threshold = float(slo_fail_threshold)
        self._lock = threading.Lock()
        self._local_capacity = float(self.c0)
        self._local_last_update = time.time()
        self._local_last_action = "init"
        self._cap_key = _k("adaptive", "capacity")
        self._action_key = _k("adaptive", "last_action")
        self._updated_key = _k("adaptive", "updated_at")
        # Optional sink for one structured record per control decision.
        self.on_decision = None
        self._emit_base_record = True
        self._seed_shared_state()

    def _seed_shared_state(self) -> None:
        if self._store.get_raw(self._cap_key) is None:
            self._store.set_raw(self._cap_key, str(int(self.c0)), ttl_s=86400)
            self._local_last_action = "init"
            self._store.set_raw(self._action_key, "init", ttl_s=86400)
        if self._store.get_raw(self._updated_key) is None:
            self._store.set_raw(self._updated_key, str(self._local_last_update), ttl_s=86400)
        if self._store.get_raw(self._action_key) is None:
            self._store.set_raw(self._action_key, "init", ttl_s=86400)

    def reset(self, c0: int | None = None) -> int:
        """Force C_hat(0) = C0 and drop recent window counters."""
        if c0 is not None:
            self.c0 = max(int(c0), 1)
        now = time.time()
        bucket = self._window_bucket(now)
        keys = [self._cap_key, self._action_key, self._updated_key]
        for offset in range(-8, 2):
            for name in WINDOW_FIELDS:
                keys.append(self._win_key(bucket + offset, name))
        self._store.delete(*keys)
        self._local_capacity = float(self.c0)
        self._local_last_update = now
        self._local_last_action = "reset"
        self._store.set_raw(self._cap_key, str(int(self.c0)), ttl_s=86400)
        self._store.set_raw(self._action_key, "reset", ttl_s=86400)
        self._store.set_raw(self._updated_key, str(now), ttl_s=86400)
        logger.info("adaptive reset capacity=%s", int(self.c0))
        return int(self.c0)

    def current_budget(self) -> int:
        self._maybe_update()
        return int(self._read_capacity())

    def snapshot(self) -> AdaptiveSnapshot:
        self._maybe_update()
        bucket = self._window_bucket()
        return AdaptiveSnapshot(
            capacity=int(self._read_capacity()),
            window_admits=self._get(self._win_key(bucket, "admits")),
            window_rejects=self._get(self._win_key(bucket, "rejects")),
            window_slo_fail=self._get(self._win_key(bucket, "slo_fail")),
            window_bedrock_429=self._get(self._win_key(bucket, "bedrock_429")),
            window_bedrock_5xx=self._get(self._win_key(bucket, "bedrock_5xx")),
            last_action=self._read_action(),
            window_s=self.window_s,
        )

    def observe(
        self,
        *,
        admitted: bool,
        slo_met: bool | None,
        bedrock_429: bool,
        ttft_ms: float | None = None,
        bedrock_5xx: bool = False,
        tier: str | None = None,
        estimated_tokens: int = 0,
        consumed_tokens: int = 0,
        queue_ms: float = 0.0,
    ) -> None:
        bucket = self._window_bucket()
        ttl = max(int(self.window_s * 4), 120)
        ops: list[tuple[str, int, int]] = []

        def add(name: str, amount: int) -> None:
            if amount:
                ops.append((self._win_key(bucket, name), int(amount), ttl))

        tier = tier if tier in TIERS else None
        add("offered_tokens", estimated_tokens)
        add("queue_ms_sum", int(queue_ms))
        if tier:
            add(f"offered_{tier}", 1)
        if admitted:
            add("admits", 1)
            add("admitted_tokens", estimated_tokens)
            add("consumed_tokens", consumed_tokens)
            if tier:
                add(f"admitted_{tier}", 1)
            if slo_met is False:
                add("slo_fail", 1)
            elif slo_met is True:
                add("slo_ok", 1)
                if tier:
                    add(f"slo_ok_{tier}", 1)
            if ttft_ms is not None:
                add(f"ttft_b{ttft_bucket_index(float(ttft_ms))}", 1)
        else:
            # Policy reject / queue timeout: demand signal for under-budgeted C_hat.
            add("rejects", 1)
        if bedrock_429:
            add("bedrock_429", 1)
        if bedrock_5xx:
            add("bedrock_5xx", 1)
        if ops:
            self._store.incr_many(ops)
        self._maybe_update()

    def _maybe_update(self) -> None:
        now = time.time()
        with self._lock:
            last = self._read_updated_at()
            if now - last < self.window_s:
                return
            prev = self._window_stats(self._window_bucket(now - self.window_s))
            cur = self._window_stats(self._window_bucket(now))
            use_cur = (cur["offered"] + cur["r429"] + cur["r5xx"]) > (prev["offered"] + prev["r429"] + prev["r5xx"])
            stats = cur if use_cur else prev
            if stats["offered"] == 0 and stats["r429"] == 0 and stats["r5xx"] == 0:
                return
            if not self._claim_window(now):
                return
            # Claim this window update.
            self._set_updated_at(now)
            capacity = self._read_capacity()
            bucket = self._window_bucket(now if use_cur else now - self.window_s)
            decided = self._decide(capacity, stats, bucket)
            if decided is None:
                return
            next_c, action = decided
            self._write_capacity(next_c)
            self._write_action(action)
            logger.info(
                "adaptive controller=%s action=%s capacity=%.0f->%.0f admits=%s rejects=%s "
                "slo_fail=%s 429=%s 5xx=%s",
                self.controller_name,
                action,
                capacity,
                next_c,
                stats["admits"],
                stats["rejects"],
                stats["fails"],
                stats["r429"],
                stats["r5xx"],
            )
            if self._emit_base_record and self.on_decision is not None:
                try:
                    self.on_decision(
                        {
                            "record_type": "controller",
                            "controller": self.controller_name,
                            "ts": now,
                            "window_bucket": bucket,
                            "capacity_before": capacity,
                            "capacity_after": next_c,
                            "action": action,
                            "source": "rule",
                            "applied_multiplier": (next_c / capacity) if capacity else None,
                            "stats": self.window_stats_full(bucket).to_dict(),
                        }
                    )
                except Exception:  # noqa: BLE001 - logging must not break admission
                    logger.exception("controller decision log failed")

    def _claim_window(self, now: float) -> bool:
        """Hook for cross-task exclusivity. The original controller does not claim."""
        del now
        return True

    def _decide(self, capacity: float, stats: dict[str, int], bucket: int) -> tuple[float, str] | None:
        """Rule-based multiplicative increase/decrease (original paper controller).

        Global health = provider signals only. Per-request SLO-fail is a local
        tenant QoS outcome (token-size jumps, queueing) and must not shrink
        C_hat or the controller cannot climb from C0.
        """
        del bucket
        return rule_based_step(
            capacity,
            offered=stats["offered"],
            rejects=stats["rejects"],
            r429=stats["r429"],
            r5xx=stats["r5xx"],
            alpha=self.alpha,
            beta=self.beta,
            c_min=self.c_min,
            c_max=self.c_max,
        )

    def _window_stats(self, bucket: int) -> dict[str, int]:
        admits = self._get(self._win_key(bucket, "admits"))
        rejects = self._get(self._win_key(bucket, "rejects"))
        return {
            "admits": admits,
            "rejects": rejects,
            "fails": self._get(self._win_key(bucket, "slo_fail")),
            "r429": self._get(self._win_key(bucket, "bedrock_429")),
            "r5xx": self._get(self._win_key(bucket, "bedrock_5xx")),
            "offered": admits + rejects,
        }

    def window_stats_full(self, bucket: int) -> WindowStats:
        """All gateway-observable counters for one window, as WindowStats."""
        values = dict(zip(WINDOW_FIELDS, self._store.mget_int([self._win_key(bucket, n) for n in WINDOW_FIELDS])))
        return WindowStats(
            window_s=self.window_s,
            admitted=values["admits"],
            rejected=values["rejects"],
            slo_ok=values["slo_ok"],
            slo_fail=values["slo_fail"],
            r429=values["bedrock_429"],
            r5xx=values["bedrock_5xx"],
            offered_tokens=values["offered_tokens"],
            admitted_tokens=values["admitted_tokens"],
            consumed_tokens=values["consumed_tokens"],
            queue_ms_sum=float(values["queue_ms_sum"]),
            tier_offered={t: values[f"offered_{t}"] for t in TIERS},
            tier_admitted={t: values[f"admitted_{t}"] for t in TIERS},
            tier_slo_ok={t: values[f"slo_ok_{t}"] for t in TIERS},
            ttft_hist=[values[f"ttft_b{i}"] for i in range(len(TTFT_BUCKETS_MS) + 1)],
        )

    def _window_bucket(self, ts: float | None = None) -> int:
        t = time.time() if ts is None else ts
        return int(t // self.window_s)

    def _win_key(self, bucket: int, name: str) -> str:
        return _k("adaptive", "w", str(bucket), name)

    def _get(self, key: str) -> int:
        return int(self._store.get_int(key))

    def _incr(self, key: str, amount: int, ttl_s: int) -> None:
        self._store.incrby(key, amount, ttl_s)

    def _read_capacity(self) -> float:
        raw = self._store.get_raw(self._cap_key)
        if raw is not None:
            return float(raw)
        return float(self._local_capacity or self.c0)

    def _write_capacity(self, value: float) -> None:
        self._local_capacity = float(value)
        self._store.set_raw(self._cap_key, str(int(value)), ttl_s=86400)

    def _read_action(self) -> str:
        raw = self._store.get_raw(self._action_key)
        return str(raw) if raw else self._local_last_action

    def _write_action(self, action: str) -> None:
        self._local_last_action = action
        self._store.set_raw(self._action_key, action, ttl_s=86400)

    def _read_updated_at(self) -> float:
        raw = self._store.get_raw(self._updated_key)
        if raw is not None:
            return float(raw)
        return self._local_last_update

    def _set_updated_at(self, ts: float) -> None:
        self._local_last_update = ts
        self._store.set_raw(self._updated_key, str(ts), ttl_s=86400)
