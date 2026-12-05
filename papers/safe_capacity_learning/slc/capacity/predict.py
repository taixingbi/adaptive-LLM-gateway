"""E3 observability and predictability (OFFLINE; runs on E1-S / E2 traces once they exist).

Information settings (strictly causal at the decision time tau = window start):
  O1 gateway-only    own requests: offered, outstanding, own nominal reservation outstanding, own TTFT of
                     first tokens already seen, own 429/503 and completions already returned
  O2 CloudWatch      O1 + per-minute AWS/Bedrock aggregates, each usable only from
                     period_end + reporting delay (measured: median 10.0 s, p90 18.2 s)
  O3 reference       O2 + experiment-side background-client state (outstanding, max_tokens, completions)
                     -- an upper-information reference, not AWS-internal state

Targets for window [tau, tau + w): any capacity-limit 503 among own requests; SLO violation share > 0.

Baselines: last value, EWMA of past labels, logistic regression. Chronological held-out runs only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from slc.capacity.analysis import _logit_fit, classify

CW_DELAY_S = 18.2  # p90 CloudWatch reporting delay measured in window 2 (conservative)


@dataclass(frozen=True)
class Window:
    run_id: str
    tau: float
    width: float


def _known_at(e: dict, tau: float) -> dict:
    """What a gateway knows about its own request e at time tau (never later information)."""
    started = e["start_ts"] < tau
    ended = e.get("end_ts") is not None and e["end_ts"] <= tau
    first = e.get("ttft_ms") is not None and e["start_ts"] + e["ttft_ms"] / 1000 <= tau
    return {"started": started, "ended": ended, "first_token_seen": first}


def o1_features(own: list[dict], tau: float, *, horizon_s: float = 30.0) -> dict:
    st = [e for e in own if tau - horizon_s <= e["start_ts"] < tau]
    outstanding = [e for e in own if e["start_ts"] < tau and not _known_at(e, tau)["ended"]]
    done = [e for e in own if _known_at(e, tau)["ended"] and e["end_ts"] >= tau - horizon_s]
    ttft = [e["ttft_ms"] for e in own if tau - horizon_s <= e["start_ts"] and _known_at(e, tau)["first_token_seen"]]
    return {
        "o1_offered": len(st), "o1_outstanding": len(outstanding),
        "o1_outstanding_nominal_m": sum(int(e.get("nominal_reservation") or 0) for e in outstanding) / 1e6,
        "o1_ttft_p50_s": float(np.median(ttft)) / 1000 if ttft else 0.0,
        "o1_recent_503": sum(classify(e) == "capacity_503" for e in done),
        "o1_recent_429": sum(classify(e) == "throttle_429" for e in done),
        "o1_completions": len(done),
    }


def o2_features(cw_rows: list[dict], tau: float, *, delay_s: float = CW_DELAY_S) -> dict:
    """cw_rows: {label, period_start_ts, period_s, value}. Only periods with period_end + delay <= tau."""
    avail = [r for r in cw_rows if r["period_start_ts"] + r["period_s"] + delay_s <= tau]
    latest: dict[str, tuple[float, float]] = {}
    for r in avail:
        if r["label"] not in latest or r["period_start_ts"] > latest[r["label"]][0]:
            latest[r["label"]] = (r["period_start_ts"], r["value"])
    g = lambda k: latest.get(k, (0, 0.0))[1]  # noqa: E731
    age = (tau - max((v[0] for v in latest.values()), default=tau - 600)) if latest else 600.0
    return {"o2_invocations": g("Invocations") / 1000, "o2_server_errors": g("InvocationServerErrors"),
            "o2_throttles": g("InvocationThrottles"), "o2_tokens_m": (g("InputTokenCount") + g("OutputTokenCount")) / 1e6,
            "o2_age_s": age}


def o3_features(bg: list[dict], tau: float, *, horizon_s: float = 30.0) -> dict:
    outstanding = [e for e in bg if e["start_ts"] < tau and not _known_at(e, tau)["ended"]]
    done = [e for e in bg if _known_at(e, tau)["ended"] and e["end_ts"] >= tau - horizon_s]
    return {"o3_bg_outstanding": len(outstanding) / 100,
            "o3_bg_outstanding_nominal_m": sum(int(e.get("nominal_reservation") or 0) for e in outstanding) / 1e6,
            "o3_bg_max_tokens_k": max((e["max_tokens"] for e in outstanding), default=0) / 1000,
            "o3_bg_recent_503": sum(classify(e) == "capacity_503" for e in done)}


def labels(own: list[dict], tau: float, width: float, *, slo_ttft_ms: float = 2000.0) -> dict:
    xs = [e for e in own if tau <= e["start_ts"] < tau + width]
    viol = [e for e in xs if not e.get("success") or (e.get("ttft_ms") or 1e18) > slo_ttft_ms]
    return {"y_503": int(any(classify(e) == "capacity_503" for e in xs)), "y_slo": int(bool(viol)), "n": len(xs)}


def build(runs: dict[str, dict], *, width: float = 5.0, info: str = "O1") -> list[dict]:
    """runs: run_id -> {"own": [...], "cw": [...], "bg": [...], "t0": float, "t1": float}."""
    out = []
    for rid in sorted(runs):
        r = runs[rid]
        tau = r["t0"]
        while tau + width <= r["t1"]:
            f = o1_features(r["own"], tau)
            if info in ("O2", "O3"):
                f |= o2_features(r.get("cw", []), tau)
            if info == "O3":
                f |= o3_features(r.get("bg", []), tau)
            lab = labels(r["own"], tau, width)
            if lab["n"]:
                out.append({"run_id": rid, "tau": tau, **f, **lab})
            tau += width
    return out


# ---------------------------------------------------------------------------
# Baselines and evaluation (chronological split by run)
# ---------------------------------------------------------------------------
def _metrics(y: np.ndarray, p: np.ndarray) -> dict:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    ll = float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()) if len(y) else None
    brier = float(((p - y) ** 2).mean()) if len(y) else None
    pos, neg = p[y == 1], p[y == 0]
    auc = None
    if len(pos) and len(neg):
        auc = float(((pos[:, None] > neg[None, :]).sum() + 0.5 * (pos[:, None] == neg[None, :]).sum()) / (len(pos) * len(neg)))
    return {"n": int(len(y)), "positives": int(y.sum()), "log_loss": ll, "brier": brier, "auc": auc}


def evaluate(rows: list[dict], *, target: str = "y_503", train_frac: float = 0.6, ewma_alpha: float = 0.3) -> dict:
    run_ids = sorted({r["run_id"] for r in rows})
    cut = max(1, int(math.floor(len(run_ids) * train_frac)))
    train_ids, test_ids = set(run_ids[:cut]), set(run_ids[cut:])
    tr = [r for r in rows if r["run_id"] in train_ids]
    te = [r for r in rows if r["run_id"] in test_ids]
    feats = sorted(k for k in rows[0] if k.startswith(("o1_", "o2_", "o3_"))) if rows else []
    base = float(np.mean([r[target] for r in tr])) if tr else 0.5
    y = np.array([r[target] for r in te], float)
    preds = {"base_rate": np.full(len(te), base)}
    lv, ew = [], []
    for i, r in enumerate(te):  # past labels only, within the same run
        prev = [x for x in te[:i] if x["run_id"] == r["run_id"]]
        lv.append(prev[-1][target] if prev else base)
        e = base
        for x in prev:
            e = ewma_alpha * x[target] + (1 - ewma_alpha) * e
        ew.append(e)
    preds["last_value"] = np.array(lv, float)
    preds["ewma"] = np.array(ew, float)
    if tr and feats:
        Xtr = np.column_stack([np.ones(len(tr))] + [[r[f] for r in tr] for f in feats])
        mu, sd = Xtr[:, 1:].mean(0), Xtr[:, 1:].std(0) + 1e-9
        Xtr[:, 1:] = (Xtr[:, 1:] - mu) / sd
        b = _logit_fit(Xtr, np.array([r[target] for r in tr], float), np.ones(len(tr)), ridge=1.0)
        Xte = np.column_stack([np.ones(len(te))] + [[r[f] for r in te] for f in feats]) if te else np.zeros((0, len(feats) + 1))
        if len(te):
            Xte[:, 1:] = (Xte[:, 1:] - mu) / sd
        preds["logistic"] = 1 / (1 + np.exp(-np.clip(Xte @ b, -30, 30)))
    return {"target": target, "train_runs": sorted(train_ids), "test_runs": sorted(test_ids), "features": feats,
            "models": {k: _metrics(y, v) for k, v in preds.items()}}
