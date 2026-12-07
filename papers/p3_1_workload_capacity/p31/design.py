"""P3.1-B/C design: load levels, measurement-duration solver, counterbalanced schedule (pure; tested).

Conditions: 4 workloads x 3 load levels = 12. Campaign: 6 blocks of 4 h, 12 slots of 20 min per block; every
condition once per block, so 6 repetitions and 72 sessions.

Ordering (counterbalanced, seeded, frozen before the campaign):
- A 12 x 12 Williams square (first row 0, 1, 11, 2, 10, 3, 9, 4, 8, 5, 7, 6; row r = first row + r mod 12).
  Its even rows (0, 2, ..., 10) are the six blocks, in seeded random order. In those rows each symbol sits
  in every third of the block (slots 1-4, 5-8, 9-12) exactly twice, and no condition has a fixed neighbour.
- Symbols map to conditions by a seeded random permutation.
- Reference-probe position: probe first if (symbol + block) is even, else probe last. Each block has 6 of
  each; each condition has 3 of each.

Measurement duration M is common to all 12 conditions: a longer light-load session would average more
short-term fluctuation and bias the load comparison (RQ1). M is the largest multiple of 5 s, at most 300 s,
whose worst-case campaign tokens fit the campaign token budget. If M < 30 s the design is infeasible
within the 150M daily quota and the runner stops and asks.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np

from p31.workload import WORKLOADS, ramp_offsets, segment_rows

LEVELS = ("light", "medium", "heavy")


def conditions() -> list[tuple[str, str]]:
    return [(w, lv) for w in WORKLOADS for lv in LEVELS]


def williams_first_row(n: int = 12) -> list[int]:
    row, lo, hi = [0], 1, n - 1
    while len(row) < n:
        row.append(lo)
        lo += 1
        if len(row) < n:
            row.append(hi)
            hi -= 1
    return row


def schedule(cfg: dict) -> list[dict]:
    c = cfg["campaign"]
    n = len(conditions())
    rng = np.random.default_rng(c["seed"])
    first = williams_first_row(n)
    rows = [0, 2, 4, 6, 8, 10][: c["blocks"]]
    rows = [rows[i] for i in rng.permutation(len(rows))]
    label = [conditions()[i] for i in rng.permutation(n)]          # symbol -> condition
    out = []
    for b, r in enumerate(rows):
        for slot, base in enumerate(first):
            sym = (base + r) % n
            w, lv = label[sym]
            out.append({"block": b, "slot": slot, "index": b * n + slot, "symbol": sym, "workload": w, "level": lv,
                        "condition": f"{w}-{lv}", "probe_first": (sym + b) % 2 == 0})
    return out


def rates(cfg: dict, c_ref: dict[str, float]) -> dict[str, float]:
    lv = cfg["campaign"]["load_levels"]
    return {f"{w}-{l}": round(lv[l] * c_ref[w], 2) for w, l in conditions()}


def block_starts(cfg: dict, mode: str | None = None) -> list[float]:
    """Block start offsets (s) from campaign start. one_day: contiguous; two_day: every 8 h (4 h gaps)."""
    c = cfg["campaign"]
    mode = mode or c["mode"]
    step = c["block_s"] * (2 if mode == "two_day" else 1)
    return [b * step for b in range(c["blocks"])]


def blocks_per_24h(cfg: dict, mode: str | None = None) -> int:
    """Most blocks any rolling 24 h window can overlap (the daily-quota unit)."""
    st = block_starts(cfg, mode)
    blk = cfg["campaign"]["block_s"]
    return max(sum(1 for s in st if s < t0 + 86400 and s + blk > t0) for t0 in st)


def session_rows(cfg: dict, s: dict, rate: float, measure_s: float) -> list[dict]:
    c = cfg["campaign"]
    off = c["offsets"]["probe_first" if s["probe_first"] else "probe_last"]
    n = cfg["common"]["prompts"]
    pr = c["probe"]
    rows = segment_rows(workload=s["workload"], phase="probe", rate=pr["rate_rps"], duration_s=pr["duration_s"],
                        start=off["probe"], n_prompts=n)
    rows += segment_rows(workload=s["workload"], phase="measure", rate=rate, duration_s=measure_s,
                         start=off["measure"], ramp_s=c["ramp_s"], n_prompts=n)
    return sorted(rows, key=lambda r: r["t"])


def timeline_problems(cfg: dict) -> list[str]:
    """Slot offsets must fit the longest measurement plus drains, with >= 5 min idle before the next slot."""
    c, p = cfg["campaign"], []
    mx, dr, pd = c["measure_s_max"], c["drain_max_s"], c["probe"]["duration_s"]
    pf, pl = c["offsets"]["probe_first"], c["offsets"]["probe_last"]
    if pf["probe"] + pd + 60 > pf["measure"]:
        p.append("probe_first: probe does not end 60 s before the measurement")
    if pl["measure"] + c["ramp_s"] + mx + dr + 60 > pl["probe"]:
        p.append("probe_last: measurement + drain does not end 60 s before the probe")
    for name, o in (("probe_first", pf), ("probe_last", pl)):
        end = max(o["measure"] + c["ramp_s"] + mx, o["probe"] + pd) + dr
        if end > c["slot_s"] - 300:
            p.append(f"{name}: activity ends at {end} s, less than 5 min before the next slot")
    if c["cloudwatch_fetch_after_s"] >= c["slot_s"]:
        p.append("CloudWatch fetch after the slot ends")
    return p


def campaign_tokens(cfg: dict, c_ref: dict[str, float], measure_s: float, *, input_tokens: dict | None = None,
                    output_tokens: dict | None = None) -> dict:
    """Requests and tokens of the whole campaign (expected and worst case: every output = max_tokens)."""
    c = cfg["campaign"]
    rt = rates(cfg, c_ref)
    req = tin = tout_exp = tout_worst = 0.0
    per_cond = {}
    for w, lv in conditions():
        r = rt[f"{w}-{lv}"]
        p = cfg["workloads"][w]
        n_meas = len(ramp_offsets(r, c["ramp_s"])) + round(r * measure_s)
        n_probe = round(c["probe"]["rate_rps"] * c["probe"]["duration_s"])
        n = (n_meas + n_probe) * c["blocks"]
        i = (input_tokens or {}).get(w, p["input_target"])
        o = (output_tokens or {}).get(w, p["output_target"])
        req += n
        tin += n * i
        tout_exp += n * o
        tout_worst += n * p["max_tokens"]
        per_cond[f"{w}-{lv}"] = {"rps": r, "requests": n, "tokens_worst": n * (i + p["max_tokens"])}
    pr = cfg["pricing_usd_per_million"]
    return {"measure_s": measure_s, "requests": int(req), "input_tokens": tin, "output_tokens_expected": tout_exp,
            "output_tokens_worst": tout_worst, "tokens_expected": tin + tout_exp, "tokens_worst": tin + tout_worst,
            "bedrock_usd_expected": tin / 1e6 * pr["input"] + tout_exp / 1e6 * pr["output"],
            "bedrock_usd_worst": tin / 1e6 * pr["input"] + tout_worst / 1e6 * pr["output"], "per_condition": per_cond}


def solve_measure_s(cfg: dict, c_ref: dict[str, float], mode: str | None = None, **kw) -> dict:
    """Largest common M whose worst-case tokens in any rolling 24 h fit the campaign token budget."""
    c = cfg["campaign"]
    share = blocks_per_24h(cfg, mode) / c["blocks"]
    best = None
    m = c["measure_s_min"]
    while m <= c["measure_s_max"]:
        t = campaign_tokens(cfg, c_ref, m, **kw)
        t["tokens_worst_per_24h"] = t["tokens_worst"] * share
        if t["tokens_worst_per_24h"] <= c["token_budget_worst"]:
            best = t
        m += c["measure_s_step"]
    if best is None:
        t = campaign_tokens(cfg, c_ref, c["measure_s_min"], **kw)
        t["tokens_worst_per_24h"] = t["tokens_worst"] * share
        return {"feasible": False, "measure_s": None, "at_minimum": t, "mode": mode or c["mode"],
                "why": f"worst case {t['tokens_worst_per_24h'] / 1e6:.1f}M tokens per rolling 24 h at "
                       f"{c['measure_s_min']} s exceeds the {c['token_budget_worst'] / 1e6:.0f}M budget"}
    return {"feasible": True, "measure_s": best["measure_s"], "tokens": best, "mode": mode or c["mode"]}


def fixed_load_scale(cfg: dict, ceiling: dict[str, float], measure_s: float = 60.0, **kw) -> float:
    """Fallback 'fixed_load': largest common scale s of the reference so that the one-day design fits at M."""
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if campaign_tokens(cfg, {w: v * mid for w, v in ceiling.items()}, measure_s, **kw)["tokens_worst"] \
                <= cfg["campaign"]["token_budget_worst"]:
            lo = mid
        else:
            hi = mid
    return round(lo, 3)


def adequacy(cfg: dict, rates_rps: dict[str, float], measure_s: float, e2e_p95_ms: dict[str, float] | None) -> dict:
    """Amendment A1 (pre-data): every session must reach steady concurrency and hold enough observations.

    In-flight requests settle about one E2E after the ramp; the steady part of the window is M - E2E_p95(W).
    Gate: steady part >= adequacy.steady_min_s and measured requests >= adequacy.min_requests for every condition."""
    a = cfg["campaign"].get("adequacy", {"steady_min_s": 30, "min_requests": 30})
    ramp = cfg["campaign"]["ramp_s"]
    rows, probs = {}, []
    for cond, r in rates_rps.items():
        w = cond.split("-")[0]
        e2e = (e2e_p95_ms or {}).get(w)
        steady = measure_s - (e2e / 1000 if e2e else 0.0)
        n = len(ramp_offsets(r, ramp)) + round(r * measure_s)
        rows[cond] = {"e2e_p95_ms": e2e, "steady_s": round(steady, 1), "requests": n}
        if steady < a["steady_min_s"]:
            probs.append(f"{cond}: steady part {steady:.1f} s < {a['steady_min_s']} s")
        if n < a["min_requests"]:
            probs.append(f"{cond}: {n} measured requests < {a['min_requests']}")
    return {"ok": not probs, "problems": probs, "per_condition": rows, "rule": a}


def freeze_design(cfg: dict, c_ref: dict[str, float], cal: dict | None = None,
                  e2e_p95_ms: dict[str, float] | None = None) -> dict:
    """Pre-registered freeze rule (PREREGISTRATION section 6, amendment A1). Returns the frozen design or an infeasibility."""
    c = cfg["campaign"]
    kw = {}
    if cal:
        kw = {"input_tokens": {w: cal[w]["input_tokens_mean"] for w in cal},
              "output_tokens": {w: cal[w]["output_tokens_mean"] for w in cal}}
    sol = solve_measure_s(cfg, c_ref, c["mode"], **kw)
    branch, ref, label = "C1 relative load, " + c["mode"], dict(c_ref), "fraction of C_ref(W)"
    if not sol["feasible"]:
        fb = c["fallback_if_infeasible"]
        if fb == "two_day":
            sol = solve_measure_s(cfg, c_ref, "two_day", **kw)
            branch = "C2 relative load, two_day (fallback)"
        elif fb == "fixed_load":
            s = fixed_load_scale(cfg, c_ref, **kw)
            ref = {w: v * s for w, v in c_ref.items()}
            sol = solve_measure_s(cfg, ref, c["mode"], **kw)
            branch, label = "C3 fixed load (fallback)", f"fixed load: fraction of {s:.3f} x C_ref(W), not of capacity"
        if not sol["feasible"]:
            return {"feasible": False, "why": sol["why"], "branch": "stop: ask the owner"}
    adq = adequacy(cfg, rates(cfg, ref), sol["measure_s"], e2e_p95_ms)
    if not adq["ok"]:
        return {"feasible": False, "why": adq["problems"], "adequacy": adq, "measure_s": sol["measure_s"],
                "branch": "stop: measurement window inadequate (A1); review with the owner"}
    d = {"feasible": True, "branch": branch, "adequacy": adq, "mode": sol["mode"], "level_label": label, "c_ref_rps": c_ref,
         "reference_rps": ref, "rates_rps": rates(cfg, ref), "measure_s": sol["measure_s"],
         "block_starts_s": block_starts(cfg, sol["mode"]), "schedule": schedule(cfg),
         "tokens": {k: v for k, v in sol["tokens"].items() if k != "per_condition"}}
    d["design_hash"] = design_hash({k: d[k] for k in ("rates_rps", "measure_s", "block_starts_s", "schedule")})
    return d


def design_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()
