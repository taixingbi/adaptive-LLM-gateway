"""Seeded, offline designs for the capacity-error phase. No AWS calls.

All schedules are deterministic functions of (config, seed), so the
pre-registered trial order can be printed and checksummed before any
billable call:

    python -m slc.capacity.designs e1r      # prints the E1-R block schedule + sha256
    python -m slc.capacity.designs e2       # E2 pilot schedule
    python -m slc.capacity.designs e1d      # E1-D grid + iso-reservation cells
    python -m slc.capacity.designs e1s      # E1-S feasibility table
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sys
from dataclasses import asdict, dataclass

import yaml

from slc.paths import CONFIG_DIR

INPUT_TOKENS = 384          # measured (formal: every successful conditioner reported 384 input tokens)
PLANNED_INPUT_TOKENS = 520  # the prompts.estimate_tokens value used for nominal reservations in window 2
MAX_TOKENS_LIMIT = 10_000   # Nova Micro: 10,001 is rejected (S2 V1)


def load(name: str) -> dict:
    return yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8"))


def nominal(n: int, max_tokens: int, input_tokens: int = INPUT_TOKENS) -> int:
    """Aggregate nominal reservation of n simultaneous requests (input + max_tokens each)."""
    return n * (input_tokens + max_tokens)


def schedule_hash(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# E1-R: confirmatory replication, randomized complete blocks
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Trial:
    trial_id: str
    session: int
    block: int
    position: int
    arm: str
    max_tokens: int
    n_treatment: int
    n_sentinel: int
    replacement: bool = False


def e1r_schedule(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load("capacity_e1r.yaml")
    arms = cfg["arms"]                         # {"R1": 128, "R2": 4096, "R3": 10000}
    rng = random.Random(f"e1r:{cfg['seed']}")
    rows = []
    n_blocks = cfg["blocks"]["n"] + cfg["blocks"]["max_replacements"]
    per_session = math.ceil(cfg["blocks"]["n"] / cfg["blocks"]["sessions"])
    for b in range(1, n_blocks + 1):
        replacement = b > cfg["blocks"]["n"]
        session = min(cfg["blocks"]["sessions"], (b - 1) // per_session + 1)
        order = list(arms)
        rng.shuffle(order)  # drawn for every block, so replacements do not change earlier blocks
        for pos, arm in enumerate(order):
            rows.append(asdict(Trial(f"e1r-b{b:02d}-{arm}", session, b, pos, arm, int(arms[arm]),
                                     cfg["workload"]["n_treatment"], cfg["workload"]["n_sentinel"], replacement)))
    return rows


# ---------------------------------------------------------------------------
# E2 pilot: foreground A at a fixed rate, background B bursts with variable max_tokens
# ---------------------------------------------------------------------------
def e2_schedule(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load("capacity_e2_pilot.yaml")
    rng = random.Random(f"e2:{cfg['seed']}")
    conds = cfg["background"]["conditions"]    # {"B0": null, "B1": 128, ...}
    rows = []
    for b in range(1, cfg["blocks"] + 1):
        order = list(conds)
        rng.shuffle(order)
        for pos, c in enumerate(order):
            rows.append({"window_id": f"e2p-b{b:02d}-{c}", "block": b, "position": pos, "condition": c,
                         "b_max_tokens": conds[c], "b_n": 0 if conds[c] is None else cfg["background"]["n"],
                         "a_rate_per_s": cfg["foreground"]["rate_per_s"], "a_max_tokens": cfg["foreground"]["max_tokens"],
                         "a_window_s": cfg["foreground"]["before_s"] + cfg["foreground"]["after_s"]})
    return rows


# ---------------------------------------------------------------------------
# E1-D: dose-response grid with iso-reservation cells
# ---------------------------------------------------------------------------
def iso_cells(r_iso: float, ns: list[int], input_tokens: int = INPUT_TOKENS) -> list[dict]:
    """(n, max_tokens) pairs with aggregate nominal reservation ~ r_iso; max_tokens rounded down to 64."""
    out = []
    for n in ns:
        m = int((r_iso / n - input_tokens) // 64 * 64)
        if 128 <= m <= MAX_TOKENS_LIMIT:
            out.append({"n": n, "max_tokens": m, "nominal": nominal(n, m), "iso_target": r_iso})
    return out


def e1d_cells(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load("capacity_e1d.yaml")
    cells = [{"kind": "grid", "n": n, "max_tokens": m, "nominal": nominal(n, m)}
             for n in cfg["concurrency"] for m in cfg["max_tokens"]]
    for r in cfg["iso_reservations"]:
        for c in iso_cells(r["target_tokens"], r["n"]):
            if not any(x["n"] == c["n"] and x["max_tokens"] == c["max_tokens"] for x in cells):
                cells.append({"kind": "iso", **c})
            else:
                next(x for x in cells if x["n"] == c["n"] and x["max_tokens"] == c["max_tokens"])["iso_target"] = r["target_tokens"]
    return cells


def e1d_schedule(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load("capacity_e1d.yaml")
    cells = e1d_cells(cfg)
    rng = random.Random(f"e1d:{cfg['seed']}")
    rows = []
    for rep in range(1, cfg["reps"] + 1):
        order = list(range(len(cells)))
        rng.shuffle(order)
        for pos, i in enumerate(order):
            c = cells[i]
            rows.append({"trial_id": f"e1d-r{rep}-n{c['n']}-m{c['max_tokens']}", "rep": rep, "position": pos, **c})
    return rows


# ---------------------------------------------------------------------------
# E1-S: sustained pressure feasibility (Little's law)
# ---------------------------------------------------------------------------
def e1s_feasibility(cfg: dict | None = None) -> list[dict]:
    """Outstanding nominal reservation L x (input + max_tokens), L = lambda x W, versus the
    per-minute flow of nominal reservations lambda x 60 x (input + max_tokens)."""
    cfg = cfg or load("capacity_e1s.yaml")
    q_tpm = cfg["quota"]["tpm"]
    rows = []
    for rate in cfg["rates_per_s"]:
        for m in cfg["max_tokens"]:
            for w in cfg["assumed_duration_s"]:
                outstanding_n = rate * w
                rows.append({"rate_per_s": rate, "rpm": rate * 60, "rpm_share": rate * 60 / cfg["quota"]["rpm"],
                             "max_tokens": m, "duration_s": w, "outstanding_requests": outstanding_n,
                             "outstanding_nominal_x_tpm": outstanding_n * (INPUT_TOKENS + m) / q_tpm,
                             "per_minute_nominal_x_tpm": rate * 60 * (INPUT_TOKENS + m) / q_tpm,
                             "per_minute_consumption_x_tpm": rate * 60 * (INPUT_TOKENS + cfg["output_tokens"]) / q_tpm})
    return rows


def e1s_schedule(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load("capacity_e1s.yaml")
    rng = random.Random(f"e1s:{cfg['seed']}")
    rows = []
    for rep in range(1, cfg["reps"] + 1):
        for d in cfg["durations_s"]:
            order = list(cfg["arms"])
            rng.shuffle(order)
            for pos, arm in enumerate(order):
                rows.append({"trial_id": f"e1s-r{rep}-d{d}-{arm}", "rep": rep, "duration_s": d, "position": pos, "arm": arm,
                             "max_tokens": cfg["arms"][arm], "rate_per_s": cfg["rate_per_s"], "n": int(cfg["rate_per_s"] * d)})
    return rows


def main(argv: list[str]) -> int:  # pragma: no cover - CLI
    what = argv[0] if argv else "e1r"
    rows = {"e1r": e1r_schedule, "e2": e2_schedule, "e1d": e1d_schedule, "e1s": e1s_feasibility}[what]()
    for r in rows:
        print(json.dumps(r))
    print(f"# {len(rows)} rows, sha256 {schedule_hash(rows)}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
