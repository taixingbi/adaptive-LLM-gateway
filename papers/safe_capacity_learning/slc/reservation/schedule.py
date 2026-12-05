"""Arrival schedules and randomized block order.

* Open-loop schedules are generated from (arrival_seed, level, repetition)
  only, so every treatment in a block sees the identical arrival times and
  the identical prompt sequence.
* Piecewise segments let the same client act as the E2 background load
  (time-varying rate and/or max_tokens) without changing code.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Arrival:
    seq: int
    t: float  # seconds from run start
    prompt_index: int
    max_tokens: int | None = None  # None = the treatment's max_tokens


@dataclass(frozen=True)
class Segment:
    start_s: float
    end_s: float
    rpm: float
    max_tokens: int | None = None


def poisson_schedule(
    *,
    rpm: float,
    duration_s: float,
    seed: str,
    n_prompts: int,
) -> list[Arrival]:
    return segmented_schedule([Segment(0.0, duration_s, rpm)], seed=seed, n_prompts=n_prompts)


def segmented_schedule(segments: list[Segment], *, seed: str, n_prompts: int) -> list[Arrival]:
    rng = random.Random(f"arrivals:{seed}")
    out: list[Arrival] = []
    seq = 0
    for seg in segments:
        if seg.rpm <= 0:
            continue
        rate = seg.rpm / 60.0
        t = seg.start_s + rng.expovariate(rate)
        while t < seg.end_s:
            out.append(Arrival(seq, t, seq % n_prompts, seg.max_tokens))
            seq += 1
            t += rng.expovariate(rate)
    return out


def block_order(treatments: list[str], *, seed: int, sweep: str, level: str, rep: int) -> list[str]:
    order = list(treatments)
    random.Random(f"order:{seed}:{sweep}:{level}:{rep}").shuffle(order)
    return order


def schedule_signature(arrivals: list[Arrival]) -> list[tuple[int, float, int]]:
    return [(a.seq, round(a.t, 9), a.prompt_index) for a in arrivals]
