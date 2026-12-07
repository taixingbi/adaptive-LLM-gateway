"""Workload profiles, prompts, open-loop schedules and quota-safe ceilings (pure; tested).

Prompts reuse the P3.0 operations-notes family (p3.workload.prompt, itself built on slc.reservation.prompts):
`padding_sentences` sets the input length and `points` the requested answer length. Both are candidates
until workload calibration (A0) measures the actual input and output token counts. max_tokens is a cap
used for the quota reservation and the worst-case budget, never a prediction of the output length.

Arrivals are open loop and deterministic: a linear ramp from 0 to the target rate over `ramp_s`, then
steady spacing 1/rate. No two requests share a dispatch instant, and no burst is ever scheduled.
"""

from __future__ import annotations

import math

import yaml

from p31 import paths
from p3.workload import prompt as _p3_prompt  # noqa: E402  (reused, unmodified)

WORKLOADS = ("W1", "W2", "W3", "W4")
CONFIG = "p3_1.yaml"


def load_config(name: str = CONFIG) -> dict:
    return yaml.safe_load((paths.CONFIG_DIR / name).read_text(encoding="utf-8"))


def prompt(cfg: dict, w: str, k: int) -> str:
    p = cfg["workloads"][w]
    return _p3_prompt(k, padding_sentences=p["padding_sentences"], points=p["points"], n_prompts=cfg["common"]["prompts"])


def corpus(cfg: dict, w: str) -> list[str]:
    return [prompt(cfg, w, k) for k in range(cfg["common"]["prompts"])]


# ---------------------------------------------------------------------------
# Arrivals
# ---------------------------------------------------------------------------
def ramp_offsets(rate: float, ramp_s: float) -> list[float]:
    """Linear ramp 0 -> rate over ramp_s: N(t) = rate t^2 / (2 ramp_s); the k-th arrival at sqrt(2 ramp_s k / rate)."""
    if ramp_s <= 0 or rate <= 0:
        return []
    n = int(math.floor(rate * ramp_s / 2))
    return [math.sqrt(2 * ramp_s * k / rate) for k in range(n)]


def steady_offsets(rate: float, duration_s: float) -> list[float]:
    n = int(round(rate * duration_s))
    return [k / rate for k in range(n)]


def segment_rows(*, workload: str, phase: str, rate: float, duration_s: float, start: float, ramp_s: float = 0.0,
                 n_prompts: int = 16, seq0: int = 0) -> list[dict]:
    """Rows of one open-loop segment. Ramp rows carry phase '<phase>_ramp' and are excluded from analysis."""
    rows = []
    seq = seq0
    for t in ramp_offsets(rate, ramp_s):
        rows.append({"workload": workload, "phase": f"{phase}_ramp", "seq": seq, "t": round(start + t, 6),
                     "prompt_index": seq % n_prompts, "rate": rate})
        seq += 1
    for t in steady_offsets(rate, duration_s):
        rows.append({"workload": workload, "phase": phase, "seq": seq, "t": round(start + ramp_s + t, 6),
                     "prompt_index": seq % n_prompts, "rate": rate})
        seq += 1
    return rows


def split_rows(rows: list[dict], k: int) -> list[list[dict]]:
    """Round-robin split across k dispatch processes (each process keeps the global order)."""
    rows = sorted(rows, key=lambda r: r["t"])
    return [rows[i::k] for i in range(k)]


# ---------------------------------------------------------------------------
# Quota-safe ceiling
# ---------------------------------------------------------------------------
def reservation_tokens(cfg: dict, w: str, input_tokens: float | None = None) -> float:
    p = cfg["workloads"][w]
    return (input_tokens if input_tokens is not None else p["input_target"]) + p["max_tokens"]


def quota_ceiling(cfg: dict, w: str, input_tokens: float | None = None) -> dict:
    """Highest planned rate keeping RPM and TPM use <= safety fraction of the applied quotas.

    'window' reservation model (conservative): each request holds input + max_tokens of TPM for its whole
    minute, so rate x 60 x (input + max_tokens) <= f x TPM. AWS documents that unused reservation is returned
    on completion (docs/AWS_QUOTA_SEMANTICS.md in the capacity study), so the true TPM headroom is larger;
    the ceiling deliberately does not rely on that.
    """
    q, f = cfg["applied_quotas"], cfg["sweep"]["quota_safety_fraction"]
    rpm_cap = f * q["rpm"] / 60.0
    tpm_cap = f * q["tpm"] / 60.0 / reservation_tokens(cfg, w, input_tokens)
    binding = "rpm" if rpm_cap <= tpm_cap else "tpm"
    return {"rps": min(rpm_cap, tpm_cap), "rpm_cap_rps": rpm_cap, "tpm_cap_rps": tpm_cap, "binding": binding}


def ladder(cfg: dict, w: str, ceiling: float | None = None) -> list[float]:
    """Sweep ladder: ladder_start, then x growth, capped at (and ending with) the quota-safe ceiling."""
    s = cfg["sweep"]
    top = ceiling if ceiling is not None else quota_ceiling(cfg, w)["rps"]
    out = [r for r in s["ladder_start"] if r < top]
    r = out[-1] if out else s["ladder_start"][0]
    while True:
        r = round(r * s["growth"], 2)
        if r >= top * 0.97:
            break
        out.append(r)
    out.append(round(top, 2))
    return out
