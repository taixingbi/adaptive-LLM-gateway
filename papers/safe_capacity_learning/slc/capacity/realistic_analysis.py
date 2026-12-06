"""Phase-2 analyses (docs/REVISED_PREREGISTRATION.md). Offline; reads the realistic.py run directories.

    python -m slc.capacity.realistic_analysis all      -> experiments/summaries/capacity/phase2_*.json

Endpoint classes come from slc.capacity.analysis.classify (frozen in phase 1):
capacity_503, other_503, throttle_429, transport, other_prov, ok, incomplete.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from slc.capacity import stats
from slc.capacity.analysis import classify
from slc.paths import RUNS_DIR, SUMMARIES_DIR

CAMPAIGN_DIR = RUNS_DIR / "capacity" / "capacity-phase-2"
OUT_DIR = SUMMARIES_DIR / "capacity"


def _q(xs, q):
    xs = [x for x in xs if x is not None]
    return float(np.quantile(xs, q)) if xs else None


def _pct(xs) -> dict:
    return {"p50": _q(xs, 0.5), "p95": _q(xs, 0.95), "p99": _q(xs, 0.99)}


def slo_met(e: dict, slo: dict) -> bool:
    if not e.get("success"):
        return False
    s = slo[e.get("kind", "short")]
    return (e.get("ttft_ms") or 1e18) <= s["ttft_ms"] and (e.get("e2e_ms") or 1e18) <= s["e2e_ms"]


def window_summary(events: list[dict], samples: list[dict], meta: dict, *, slo: dict) -> dict:
    """One client window. Rates use offered (= dispatched) requests as the denominator (intention to treat)."""
    spec = meta["spec"]
    dur = float(spec["duration_s"])
    n = len(events)
    c = defaultdict(int)
    for e in events:
        c[classify(e)] += 1
    ok = [e for e in events if e.get("success")]
    starts = sorted(e["start_ts"] for e in events)
    late = [1000 * e["dispatch_lateness_s"] for e in events if e.get("dispatch_lateness_s") is not None]
    inflight = [s["in_flight"] for s in samples]
    cpu = [s["cpu_cores"] for s in samples if s.get("cpu_cores") is not None]
    tin = [e["input_tokens"] for e in ok if e.get("input_tokens") is not None]
    tout = [e["output_tokens"] for e in ok if e.get("output_tokens") is not None]
    e2e = [e["e2e_ms"] for e in ok]
    span = (starts[-1] - starts[0]) if len(starts) > 1 else None
    n_slo = sum(slo_met(e, slo) for e in events)
    return {
        "n_scheduled": meta["n_scheduled"], "n_dispatched": meta["n_dispatched"], "stopped": meta.get("stopped"),
        "duration_s": dur,
        "offered_rps": meta["n_scheduled"] / dur,
        "achieved_rps": n / dur,
        "dispatch_span_s": span,
        "lateness_ms": {"p50": _q(late, 0.5), "p99": _q(late, 0.99), "max": max(late) if late else None},
        "in_flight_mean": float(np.mean(inflight)) if inflight else 0.0,   # sampled; includes pre-t0 idle lead time
        "in_flight_mean_dispatch": _in_flight_exact(events),
        "in_flight_max": max(inflight) if inflight else 0,
        "little_L": (n / dur) * (float(np.mean(e2e)) / 1000) if e2e else None,
        "n_ok": c["ok"], "n_503": c["capacity_503"] + c["other_503"], "n_capacity_503": c["capacity_503"],
        "n_429": c["throttle_429"], "n_transport": c["transport"], "n_other_prov": c["other_prov"],
        "n_incomplete": c["incomplete"],
        "any_503_share": (c["capacity_503"] + c["other_503"]) / n if n else None,
        "throttle_share": c["throttle_429"] / n if n else None,
        "provider_error_share": (c["capacity_503"] + c["other_503"] + c["throttle_429"] + c["other_prov"]) / n if n else None,
        "transport_share": c["transport"] / n if n else None,
        "success_share": c["ok"] / n if n else None,
        "success_rps": c["ok"] / dur,
        "slo_goodput_rps": n_slo / dur, "slo_share": n_slo / n if n else None,
        "ttft_ms": _pct([e.get("ttft_ms") for e in ok]),
        "e2e_ms": _pct(e2e),
        "input_tokens": {"mean": float(np.mean(tin)) if tin else None, "sum": int(sum(tin))},
        "output_tokens": {"mean": float(np.mean(tout)) if tout else None, "p99": _q(tout, 0.99), "sum": int(sum(tout))},
        "max_tokens_stop_share": (sum(e.get("stop_reason") == "max_tokens" for e in ok) / len(ok)) if ok else None,
        "actual_tpm": (sum(tin) + sum(tout)) / dur * 60,
        "nominal_reservation_outstanding_mean": _outstanding(events, "nominal_reservation"),
        "consumption_outstanding_mean": _outstanding(events, "estimated_consumption"),
        "cpu_util": (float(np.mean(cpu)) / 4.0) if cpu else None,
        "cpu_cores_max": max(cpu) if cpu else None,
        "rss_mb_max": max((s["rss_mb"] for s in samples), default=None),
        "fds_max": max((s["fds"] or 0 for s in samples), default=None),
        "tcp443_max": max((s["tcp443"] or 0 for s in samples), default=None),
        "new_connections": meta.get("new_connections"), "dropped_connections": meta.get("dropped_connections"),
        "kinds": {k: sum(e.get("kind") == k for e in events) for k in ("short", "long")},
    }


def _in_flight_exact(events: list[dict]) -> float | None:
    """Time-average number of requests in flight between the first and the last dispatch (from request timestamps)."""
    xs = [(e["start_ts"], e["end_ts"]) for e in events if e.get("end_ts")]
    if len(xs) < 2:
        return None
    lo, hi = min(a for a, _ in xs), max(a for a, _ in xs)
    if hi <= lo:
        return None
    return sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in xs) / (hi - lo)


def _outstanding(events: list[dict], field: str) -> float | None:
    """Time-average of the sum of `field` over requests in flight during the dispatch span."""
    xs = [(e["start_ts"], e["end_ts"], e.get(field)) for e in events if e.get(field) is not None and e.get("end_ts")]
    if len(xs) < 2:
        return None
    lo, hi = min(x[0] for x in xs), max(x[1] for x in xs)
    return sum(v * (b - a) for a, b, v in xs) / (hi - lo) if hi > lo else None


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def load_windows(stage: str, root: Path = CAMPAIGN_DIR, *, recompute: bool = True) -> list[dict]:
    """windows.jsonl rows; with recompute, summaries are rebuilt from the raw files by the current window_summary."""
    p = root / stage / "windows.jsonl"
    rows = [json.loads(x) for x in p.open()] if p.exists() else []
    if recompute:
        slo = _slo()
        for w in rows:
            pre = root / stage / f"{w['window_id']}.{w['role']}"
            if Path(f"{pre}.meta.json").exists():
                ev = [json.loads(x) for x in open(f"{pre}.requests.jsonl")]
                sm = [json.loads(x) for x in open(f"{pre}.samples.jsonl")]
                w["summary"] = window_summary(ev, sm, json.loads(Path(f"{pre}.meta.json").read_text()), slo=slo)
    return rows


def _slo() -> dict:
    from slc.capacity import designs

    return designs.load("capacity_phase2.yaml")["slo"]


def load_events(stage: str, window_id: str, role: str, root: Path = CAMPAIGN_DIR) -> list[dict]:
    p = root / stage / f"{window_id}.{role}.requests.jsonl"
    return [json.loads(x) for x in p.open()] if p.exists() else []


# ---------------------------------------------------------------------------
# Paired comparison helper (pre-registered)
# ---------------------------------------------------------------------------
def paired(diffs: list[float], *, margin: float | None = None) -> dict:
    d = [x for x in diffs if x is not None and not (isinstance(x, float) and math.isnan(x))]
    ci = stats.mean_ci(d)
    p = stats.sign_flip_test(d) if d else None
    out = {**ci, "p_sign_flip": p, "n_pos": sum(x > 0 for x in d), "n_neg": sum(x < 0 for x in d),
           "n_zero": sum(x == 0 for x in d)}
    if margin is not None and ci.get("ci95"):
        lo, hi = ci["ci95"]
        out["margin"] = margin
        out["equivalent"] = -margin < lo and hi < margin
    return out


def holm(ps: dict, alpha: float = 0.05) -> dict:
    items = sorted((p, k) for k, p in ps.items() if p is not None)
    m, out, stop = len(items), {}, False
    for i, (p, k) in enumerate(items):
        thr = alpha / (m - i)
        rej = (not stop) and p <= thr
        stop = stop or not rej
        out[k] = {"p": p, "threshold": thr, "reject": rej}
    return out


# ---------------------------------------------------------------------------
# E: reservation sensitivity
# ---------------------------------------------------------------------------
E_VALID = {"max_transport_share": 0.01, "max_lateness_p99_ms": 100.0}


def e_valid(s: dict) -> list[str]:
    """Outcome-blind window validity (never reads provider-error or latency fields)."""
    out = []
    if s["n_dispatched"] < s["n_scheduled"]:
        out.append("aborted")
    if (s["transport_share"] or 0) > E_VALID["max_transport_share"]:
        out.append("transport")
    if (s["lateness_ms"]["p99"] or 0) > E_VALID["max_lateness_p99_ms"]:
        out.append("dispatch lateness")
    return out


def e_analyze(windows: list[dict], *, ttft_margin_frac: float = 0.05, err_margin: float = 0.002) -> dict:
    by = defaultdict(dict)
    invalid = []
    for w in windows:
        v = e_valid(w["summary"])
        if v:
            invalid.append({"window_id": w["window_id"], "why": v})
        by[w["block"]][w["arm"]] = (w["summary"], not v)
    blocks = sorted(b for b, arms in by.items() if len(arms) == 3 and all(ok for _, ok in arms.values()))
    if not blocks:
        return {"blocks_valid": [], "invalid_windows": invalid}

    def m(b, arm, f):
        return f(by[b][arm][0])

    ttft50 = lambda s: s["ttft_ms"]["p50"]  # noqa: E731
    err = lambda s: s["provider_error_share"]  # noqa: E731
    base_ttft = float(np.median([m(b, "R1", ttft50) for b in blocks]))
    prim = {
        "errors_R3_minus_R1": paired([m(b, "R3", err) - m(b, "R1", err) for b in blocks], margin=err_margin),
        "ttft_p50_R3_minus_R1_ms": paired([m(b, "R3", ttft50) - m(b, "R1", ttft50) for b in blocks],
                                          margin=ttft_margin_frac * base_ttft),
    }
    sec = {}
    metrics = {"ttft_p95_ms": lambda s: s["ttft_ms"]["p95"], "ttft_p99_ms": lambda s: s["ttft_ms"]["p99"],
               "e2e_p50_ms": lambda s: s["e2e_ms"]["p50"], "e2e_p95_ms": lambda s: s["e2e_ms"]["p95"],
               "success_rps": lambda s: s["success_rps"], "slo_goodput_rps": lambda s: s["slo_goodput_rps"],
               "any_503_share": lambda s: s["any_503_share"], "throttle_share": lambda s: s["throttle_share"],
               "ttft_p50_ms": ttft50, "provider_error_share": err,
               "output_tokens_mean": lambda s: s["output_tokens"]["mean"]}
    for name, f in metrics.items():
        for a, b_ in (("R3", "R1"), ("R2", "R1"), ("R3", "R2")):
            sec[f"{name}_{a}_minus_{b_}"] = paired([m(b, a, f) - m(b, b_, f) for b in blocks])
    per_arm = {arm: {name: [m(b, arm, f) for b in blocks] for name, f in metrics.items()} for arm in ("R1", "R2", "R3")}
    for arm in per_arm:
        per_arm[arm]["nominal_outstanding_mean"] = [by[b][arm][0]["nominal_reservation_outstanding_mean"] for b in blocks]
        per_arm[arm]["consumption_outstanding_mean"] = [by[b][arm][0]["consumption_outstanding_mean"] for b in blocks]
        per_arm[arm]["max_tokens_stop_share"] = [by[b][arm][0]["max_tokens_stop_share"] for b in blocks]
        per_arm[arm]["errors_total"] = int(sum(by[b][arm][0]["n_503"] + by[b][arm][0]["n_429"] for b in blocks))
        per_arm[arm]["offered_total"] = int(sum(by[b][arm][0]["n_dispatched"] for b in blocks))
    h = holm({k: v["p_sign_flip"] for k, v in prim.items()})
    reading = {}
    for k, v in prim.items():
        if h.get(k, {}).get("reject"):
            reading[k] = "difference (Holm-adjusted)"
        elif v.get("equivalent"):
            reading[k] = "equivalent within the pre-registered margin"
        else:
            reading[k] = "inconclusive"
    return {"blocks_valid": blocks, "invalid_windows": invalid, "base_ttft_p50_ms": base_ttft, "primary": prim,
            "holm": h, "reading": reading, "secondary": sec, "per_arm": per_arm}


# ---------------------------------------------------------------------------
# F: cross-client interference
# ---------------------------------------------------------------------------
def f_analyze(windows: list[dict], *, ttft_margin_frac: float = 0.05, err_margin: float = 0.002) -> dict:
    A = defaultdict(dict)
    B = defaultdict(dict)
    invalid = []
    for w in windows:
        (A if w["role"] == "A" else B)[w["rep"]][w["condition"]] = w["summary"]
        if w["role"] == "A" and e_valid(w["summary"]):
            invalid.append({"window_id": w["window_id"], "why": e_valid(w["summary"])})
    bad = {(i["window_id"]) for i in invalid}
    conds = sorted({c for r in A.values() for c in r})
    reps = sorted(r for r in A if set(A[r]) == set(conds) and not any(f"F-r{r}-{c}" in bad for c in conds))
    if not reps or "B0" not in conds:
        return {"reps_valid": reps, "invalid_windows": invalid}
    ttft50 = lambda s: s["ttft_ms"]["p50"]  # noqa: E731
    err = lambda s: s["provider_error_share"]  # noqa: E731
    base = float(np.median([A[r]["B0"]["ttft_ms"]["p50"] for r in reps]))
    prim = {"A_ttft_p50_B2_minus_B0_ms": paired([ttft50(A[r]["B2"]) - ttft50(A[r]["B0"]) for r in reps],
                                                margin=ttft_margin_frac * base),
            "A_errors_B2_minus_B0": paired([err(A[r]["B2"]) - err(A[r]["B0"]) for r in reps], margin=err_margin)}
    h = holm({k: v["p_sign_flip"] for k, v in prim.items()})
    metrics = {"ttft_p50_ms": ttft50, "ttft_p95_ms": lambda s: s["ttft_ms"]["p95"], "ttft_p99_ms": lambda s: s["ttft_ms"]["p99"],
               "e2e_p50_ms": lambda s: s["e2e_ms"]["p50"], "e2e_p95_ms": lambda s: s["e2e_ms"]["p95"],
               "provider_error_share": err, "slo_goodput_rps": lambda s: s["slo_goodput_rps"],
               "success_rps": lambda s: s["success_rps"]}
    sec = {f"A_{n}_{c}_minus_B0": paired([f(A[r][c]) - f(A[r]["B0"]) for r in reps])
           for n, f in metrics.items() for c in conds if c != "B0"}
    bg = {c: {"B_offered_rps": [B[r][c]["offered_rps"] for r in reps if c in B[r]],
              "B_errors": int(sum(B[r][c]["n_503"] + B[r][c]["n_429"] for r in reps if c in B[r])),
              "B_ttft_p50_ms": [B[r][c]["ttft_ms"]["p50"] for r in reps if c in B[r]]} for c in conds if c != "B0"}
    reading = {}
    for k, v in prim.items():
        if h.get(k, {}).get("reject"):
            reading[k] = "foreground difference (Holm-adjusted)"
        elif v.get("equivalent"):
            reading[k] = "no interference within the pre-registered margin"
        else:
            reading[k] = "inconclusive"
    return {"reps_valid": reps, "invalid_windows": invalid, "base_A_ttft_p50_ms": base, "primary": prim, "holm": h,
            "reading": reading, "secondary": sec, "background": bg,
            "A_per_condition": {c: {n: [f(A[r][c]) for r in reps] for n, f in metrics.items()} for c in conds}}


# ---------------------------------------------------------------------------
# C / D descriptive
# ---------------------------------------------------------------------------
KEYS = ("offered_rps", "achieved_rps", "in_flight_mean", "in_flight_mean_dispatch", "in_flight_max", "little_L", "lateness_ms", "ttft_ms", "e2e_ms",
        "n_dispatched", "n_503", "n_429", "n_transport", "success_share", "slo_share", "slo_goodput_rps", "actual_tpm",
        "nominal_reservation_outstanding_mean", "consumption_outstanding_mean", "cpu_util", "rss_mb_max", "fds_max",
        "tcp443_max", "new_connections", "dropped_connections", "input_tokens", "output_tokens", "kinds",
        "max_tokens_stop_share")


def table(windows: list[dict]) -> list[dict]:
    return [{"window_id": w["window_id"], **{k: w.get(k) for k in ("level", "rep", "condition", "arm", "block")},
             "shape_id": w["window_id"].split("-")[-1] if w["window_id"].startswith("D-") else None,
             **{k: w["summary"].get(k) for k in KEYS}} for w in windows]


def d_analyze(windows: list[dict]) -> dict:
    rows = table(windows)
    by = defaultdict(list)
    for r in rows:
        by[r["shape_id"]].append(r)
    agg = {}
    for sid, rs in sorted(by.items()):
        agg[sid] = {k: [r[k] for r in rs] for k in ("achieved_rps", "in_flight_mean", "in_flight_max", "ttft_ms", "e2e_ms",
                                                     "n_503", "n_429", "n_transport", "slo_share", "actual_tpm",
                                                     "nominal_reservation_outstanding_mean")}
    return {"windows": rows, "by_shape": agg}


# ---------------------------------------------------------------------------
# CloudWatch delay (stage G)
# ---------------------------------------------------------------------------
def cw_delays(rows: list[dict]) -> dict:
    from slc.reservation.cw_monitor import delays

    d = delays([r for r in rows if "label" in r])
    fs = [x["first_seen_s"] for x in d if x["final_value"] > 0]
    st = [x["settled_s"] for x in d if x["final_value"] > 0]
    return {"n_minutes": len(fs), "first_seen_s": _pct(fs), "settled_s": _pct(st),
            "revised_share": (sum(x["revised"] for x in d if x["final_value"] > 0) / len(fs)) if fs else None}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for st in ("S", "C", "D"):
        w = load_windows(st)
        if w:
            out[st] = d_analyze(w) if st == "D" else {"windows": table(w)}
    for st, f in (("E", e_analyze), ("F", f_analyze)):
        w = load_windows(st)
        if w:
            out[st] = f(w)
        p = CAMPAIGN_DIR / st / "cloudwatch_poll.jsonl"
        if p.exists():
            out[f"{st}_cloudwatch_delay"] = cw_delays([json.loads(x) for x in p.open()])
    (OUT_DIR / "phase2_analysis.json").write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps({k: list(v)[:8] if isinstance(v, dict) else v for k, v in out.items()}, indent=1, default=str)[:3000])
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
