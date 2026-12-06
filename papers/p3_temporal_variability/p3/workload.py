"""Prompt corpus and deterministic schedules (pure; tested).

The corpus is the operations-notes family validated in the capacity study (slc.reservation.prompts),
padded to ~1,000 input tokens, with an instruction asking for a fixed number of numbered points so
that the actual output length is well below max_tokens (1,000). Calibration measures the real input
and output token counts and freezes padding/points before the campaign; max_tokens is a cap, not a
prediction of the generated length.
"""

from __future__ import annotations

import yaml

from p3 import paths
from slc.reservation.prompts import TOPICS, _SENTENCE  # noqa: E402  (reused, unmodified)

_INSTRUCTION = (
    "Using only the notes above, write exactly {points} numbered points about {topic}. "
    "Each point must be one sentence of 10 to 12 words. "
    "Do not add a title, introduction, or conclusion."
)


def load_config(name: str = "p3_0_24h.yaml") -> dict:
    return yaml.safe_load((paths.CONFIG_DIR / name).read_text(encoding="utf-8"))


def prompt(k: int, *, padding_sentences: int, points: int, n_prompts: int = 16) -> str:
    topic = TOPICS[k % n_prompts]
    body = " ".join(_SENTENCE.format(i=i + 1, topic=topic) for i in range(padding_sentences))
    return f"{body}\n\n{_INSTRUCTION.format(points=points, topic=topic)}"


def corpus(cfg: dict) -> list[str]:
    w = cfg["workload"]
    return [prompt(k, padding_sentences=w["padding_sentences"], points=w["points"], n_prompts=w["prompts"])
            for k in range(w["prompts"])]


def steady(rate: float, duration_s: float) -> list[float]:
    """Open-loop steady arrivals: offsets k / rate in [0, duration)."""
    n = int(round(rate * duration_s))
    return [k / rate for k in range(n)]


def window_schedule(cfg: dict) -> list[dict]:
    """Requests of one window, offsets from the window start S. Identical for every window.

    Prompt order restarts at 0 in each phase, so every window sends the same prompts in the same order.
    """
    w = cfg["window"]
    out = []
    b, f = w["baseline"], w["fixed"]
    for k, t in enumerate(steady(b["rate_rps"], b["duration_s"])):
        out.append({"phase": "baseline", "seq": k, "t": round(t, 6), "prompt_index": k % cfg["workload"]["prompts"]})
    for k, t in enumerate(steady(f["rate_rps"], f["duration_s"])):
        out.append({"phase": "fixed", "seq": k, "t": round(b["duration_s"] + t, 6),
                    "prompt_index": k % cfg["workload"]["prompts"]})
    return out


def window_starts(first_start: float, cfg: dict) -> list[float]:
    w = cfg["window"]
    return [first_start + i * w["period_s"] for i in range(w["count"])]


def first_start_after(now: float, cfg: dict, *, lead_s: float = 600) -> float:
    """Next UTC hh:00:00 or hh:30:00 at least lead_s from now."""
    p = cfg["window"]["period_s"]
    t = now + lead_s
    return float(((int(t) // p) + 1) * p)
