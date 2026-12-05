"""Disjoint LinUCB over the discrete capacity-multiplier action set.

Pure Python (no numpy) so it runs unchanged in the gateway image and in the
offline simulator. A_inv is maintained with Sherman-Morrison updates.
"""

from __future__ import annotations

import math
import random

from app.capacity.defaults import TAIL_REF_MS
from app.capacity.stats import WindowStats

FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    "log_capacity_pos",  # log(C/C0) / log(Cmax/C0)
    "demand_ratio",  # min(offered_tpm / C, 3) / 3
    "consumed_ratio",  # min(consumed_tpm / C, 3) / 3
    "demand_delta",  # (offered_tpm - prev_offered_tpm) / C, clipped to [-1, 1]
    "admission_rate",
    "reject_rate",
    "provider_429_rate",
    "provider_5xx_rate",
    "conditional_slo",
    "effective_goodput",
    "p50_ttft_norm",
    "p95_ttft_norm",
    "p99_ttft_norm",
    "queue_ms_mean_norm",
    "p1_fraction",
    "p3_fraction",
)


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _ttft_norm(value: float | None) -> float:
    if value is None:
        return 0.0
    return _clip(value / TAIL_REF_MS, 0.0, 2.0) / 2.0


def build_features(
    stats: WindowStats,
    capacity: float,
    *,
    c0: float,
    c_max: float,
    prev_offered_tpm: float | None,
) -> list[float]:
    cap = max(float(capacity), 1.0)
    span = math.log(c_max / c0) if c_max > c0 else 1.0
    prev = stats.offered_tpm if prev_offered_tpm is None else prev_offered_tpm
    x = [
        1.0,
        math.log(cap / c0) / span,
        _clip(stats.offered_tpm / cap, 0.0, 3.0) / 3.0,
        _clip(stats.consumed_tpm / cap, 0.0, 3.0) / 3.0,
        _clip((stats.offered_tpm - prev) / cap, -1.0, 1.0),
        stats.admission_rate,
        stats.reject_rate,
        _clip(stats.rate_429, 0.0, 1.0),
        _clip(stats.rate_5xx, 0.0, 1.0),
        stats.conditional_slo,
        stats.effective_goodput,
        _ttft_norm(stats.ttft_quantile(0.50)),
        _ttft_norm(stats.ttft_quantile(0.95)),
        _ttft_norm(stats.ttft_quantile(0.99)),
        _clip(stats.queue_ms_mean / 1000.0, 0.0, 2.0) / 2.0,
        stats.tier_fraction("P1"),
        stats.tier_fraction("P3"),
    ]
    if len(x) != len(FEATURE_NAMES):  # pragma: no cover - programming error
        raise AssertionError("feature vector / FEATURE_NAMES mismatch")
    return [float(v) if math.isfinite(v) else 0.0 for v in x]


class LinUCB:
    def __init__(self, n_actions: int, dim: int, *, alpha: float, ridge_lambda: float, seed: int) -> None:
        if n_actions <= 0 or dim <= 0:
            raise ValueError("n_actions and dim must be positive")
        self.n_actions = n_actions
        self.dim = dim
        self.alpha = float(alpha)
        self.ridge_lambda = float(ridge_lambda)
        self.seed = int(seed)
        self.rng = random.Random(self.seed)
        inv = 1.0 / self.ridge_lambda
        self.A_inv = [[[inv if i == j else 0.0 for j in range(dim)] for i in range(dim)] for _ in range(n_actions)]
        self.b = [[0.0] * dim for _ in range(n_actions)]
        self.counts = [0] * n_actions

    # -- linear algebra helpers --------------------------------------------
    @staticmethod
    def _matvec(m: list[list[float]], v: list[float]) -> list[float]:
        return [sum(row[j] * v[j] for j in range(len(v))) for row in m]

    @staticmethod
    def _dot(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))

    def scores(self, x: list[float]) -> list[float]:
        out = []
        for a in range(self.n_actions):
            ainv_x = self._matvec(self.A_inv[a], x)
            theta = self._matvec(self.A_inv[a], self.b[a])
            mean = self._dot(theta, x)
            width = math.sqrt(max(self._dot(x, ainv_x), 0.0))
            out.append(mean + self.alpha * width)
        return out

    def select(self, x: list[float]) -> tuple[int, list[float]]:
        if len(x) != self.dim:
            raise ValueError(f"expected {self.dim} features, got {len(x)}")
        scores = self.scores(x)
        best = max(scores)
        ties = [i for i, s in enumerate(scores) if math.isclose(s, best, rel_tol=1e-12, abs_tol=1e-12)]
        return self.rng.choice(ties), scores

    def update(self, action: int, x: list[float], reward: float) -> None:
        if not (0 <= action < self.n_actions):
            raise ValueError(f"action {action} out of range")
        if not math.isfinite(reward):
            raise ValueError("reward must be finite")
        a_inv = self.A_inv[action]
        u = self._matvec(a_inv, x)
        denom = 1.0 + self._dot(x, u)
        for i in range(self.dim):
            ui = u[i] / denom
            row = a_inv[i]
            for j in range(self.dim):
                row[j] -= ui * u[j]
        self.b[action] = [bi + reward * xi for bi, xi in zip(self.b[action], x)]
        self.counts[action] += 1

    # -- persistence -------------------------------------------------------
    def to_state(self) -> dict:
        version, internal, gauss = self.rng.getstate()
        return {
            "n_actions": self.n_actions,
            "dim": self.dim,
            "alpha": self.alpha,
            "ridge_lambda": self.ridge_lambda,
            "seed": self.seed,
            "A_inv": self.A_inv,
            "b": self.b,
            "counts": self.counts,
            "rng": [version, list(internal), gauss],
        }

    @classmethod
    def from_state(cls, state: dict) -> "LinUCB":
        model = cls(
            int(state["n_actions"]),
            int(state["dim"]),
            alpha=float(state["alpha"]),
            ridge_lambda=float(state["ridge_lambda"]),
            seed=int(state["seed"]),
        )
        model.A_inv = [[list(map(float, row)) for row in mat] for mat in state["A_inv"]]
        model.b = [list(map(float, row)) for row in state["b"]]
        model.counts = [int(c) for c in state["counts"]]
        if state.get("rng"):
            version, internal, gauss = state["rng"]
            model.rng.setstate((version, tuple(internal), gauss))
        return model
