"""Pre-registered analyses for E1-R and the E2 pilot, plus E1-D / E1-S analyses (prepared offline).

    python -m slc.capacity.analysis e1r  RUN_DIR   -> RUN_DIR/analysis.json (+ figures)
    python -m slc.capacity.analysis e2p  RUN_DIR
    python -m slc.capacity.analysis e1d  RUN_DIR
    python -m slc.capacity.analysis e1s  RUN_DIR

Event schema = slc.reservation.client.invoke_stream events plus the runner's
meta: trial_id / window_id, block, session, arm, role, proc, fire_at.

Endpoint definitions (frozen with docs/E1R_PREREGISTRATION.md):
  capacity_503  error_code == ServiceUnavailableException AND http_status == 503 AND
                "capacity limit" in error_message                  (provider capacity-limit 503)
  any_503       http_status == 503 (any provider 503)
  throttle_429  error_code in THROTTLE_CODES
  transport     error with no HTTP response (client transport error; never a provider endpoint)
  other_prov    any other error that carries an HTTP status (unknown provider error)
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from slc.capacity import stats
from slc.reservation.client import THROTTLE_CODES

CAP_CODE = "ServiceUnavailableException"


# ---------------------------------------------------------------------------
# Request classification
# ---------------------------------------------------------------------------
def classify(e: dict) -> str:
    code, status = e.get("error_code"), e.get("http_status")
    if code is None:
        return "ok" if e.get("success") else "incomplete"
    if code == CAP_CODE and status == 503 and "capacity limit" in (e.get("error_message") or "").lower():
        return "capacity_503"
    if status == 503:
        return "other_503"
    if code in THROTTLE_CODES:
        return "throttle_429"
    if status is None:
        return "transport"
    return "other_prov"


def _q(xs, q):
    xs = [x for x in xs if x is not None]
    return float(np.quantile(xs, q)) if xs else None


def trial_summary(events: list[dict], role: str) -> dict:
    xs = [e for e in events if e.get("role") == role]
    c = defaultdict(int)
    for e in xs:
        c[classify(e)] += 1
    n = len(xs)
    reached = n - c["transport"]
    ok = [e for e in xs if e.get("success")]
    starts = [e["start_ts"] for e in xs if e.get("start_ts") is not None]
    return {
        "n_offered": n, "n_reached": reached, **{f"n_{k}": c[k] for k in ("capacity_503", "other_503", "throttle_429",
                                                                          "transport", "other_prov", "ok", "incomplete")},
        "capacity_503_share": c["capacity_503"] / n if n else None,
        "capacity_503_share_reached": c["capacity_503"] / reached if reached else None,
        "any_503_share": (c["capacity_503"] + c["other_503"]) / n if n else None,
        "throttle_share": c["throttle_429"] / n if n else None,
        "transport_share": c["transport"] / n if n else None,
        "other_provider_share": c["other_prov"] / n if n else None,
        "success_share": c["ok"] / n if n else None,
        "ttft_ms": {p: _q([e.get("ttft_ms") for e in ok], p) for p in (0.5, 0.95, 0.99)},
        "e2e_ms": {p: _q([e.get("e2e_ms") for e in ok], p) for p in (0.5, 0.95, 0.99)},
        "input_tokens_mean": float(np.mean([e["input_tokens"] for e in ok])) if ok else None,
        "output_tokens_mean": float(np.mean([e["output_tokens"] for e in ok])) if ok else None,
        "output_tokens_p99": _q([e.get("output_tokens") for e in ok], 0.99),
        "max_tokens_stop_share": sum(e.get("stop_reason") == "max_tokens" for e in ok) / len(ok) if ok else None,
        "nominal_offered": sum(int(e.get("nominal_reservation") or 0) for e in xs),
        "nominal_reached_admitted": sum(int(e.get("nominal_reservation") or 0) for e in xs
                                        if classify(e) not in ("transport", "throttle_429")),
        "dispatch_spread_s": (max(starts) - min(starts)) if starts else None,
        "capacity_503_by_proc": dict(sorted(_count_by(xs, "proc", lambda e: classify(e) == "capacity_503").items())),
    }


def _count_by(xs, key, pred):
    out = defaultdict(int)
    for e in xs:
        if pred(e):
            out[str(e.get(key))] += 1
    return out


# ---------------------------------------------------------------------------
# E1-R
# ---------------------------------------------------------------------------
def e1r_validity(t: dict, trial_meta: dict, vcfg: dict) -> list[str]:
    """Outcome-blind validity flags (never look at 503s)."""
    flags = []
    if t["dispatch_spread_s"] is None or t["dispatch_spread_s"] > vcfg["max_dispatch_spread_s"]:
        flags.append("dispatch_spread")
    if t["transport_share"] is None or t["transport_share"] > vcfg["max_treatment_client_error_share"]:
        flags.append("treatment_transport_errors")
    if trial_meta.get("warmups_running_at_fire", 0) > vcfg["max_warmups_running_at_fire"]:
        flags.append("warmups_running_at_fire")
    if trial_meta.get("aborted"):
        flags.append("aborted")
    return flags


def page_trend_test(blocks: list[list[float]], *, n_perm: int = 20_000, seed: int = 0) -> dict:
    """Page's L for ordered alternatives (R1 < R2 < R3), within-block permutation p (one-sided)."""
    a = np.asarray(blocks, float)
    if len(a) < 2:
        return {"n_blocks": len(a), "L": None, "p_one_sided": None}
    rng = np.random.default_rng(seed)

    def ranks(m):
        r = np.empty_like(m)
        for i, row in enumerate(m):
            order = row.argsort(kind="mergesort")
            rr = np.empty(len(row))
            rr[order] = np.arange(1, len(row) + 1)
            for v in np.unique(row):
                rr[row == v] = rr[row == v].mean()
            r[i] = rr
        return r

    w = np.arange(1, a.shape[1] + 1)
    L = float((ranks(a) * w).sum())
    hits = 0
    for _ in range(n_perm):
        perm = np.array([rng.permutation(row) for row in a])
        hits += float((ranks(perm) * w).sum()) >= L - 1e-9
    return {"n_blocks": len(a), "L": L, "p_one_sided": (1 + hits) / (1 + n_perm)}


def e1r_analyze(trials: list[dict], events: list[dict], cfg: dict) -> dict:
    """trials: runner trial records (trial_id, block, arm, warmups_running_at_fire, ...)."""
    by = defaultdict(list)
    for e in events:
        by[e["trial_id"]].append(e)
    rows = {}
    for t in trials:
        s = trial_summary(by[t["trial_id"]], "treatment")
        s["sentinel"] = trial_summary(by[t["trial_id"]], "sentinel")
        s["flags"] = e1r_validity(s, t, cfg["validity"])
        rows[t["trial_id"]] = {"block": t["block"], "arm": t["arm"], "session": t.get("session"), **s}
    blocks = defaultdict(dict)
    for tid, r in rows.items():
        blocks[r["block"]][r["arm"]] = r
    arms = list(cfg["arms"])
    complete = sorted(b for b, v in blocks.items() if all(a in v for a in arms))
    valid = [b for b in complete if not any(blocks[b][a]["flags"] for a in arms)][: cfg["blocks"]["n"]]
    t_arm, c_arm = cfg["primary"]["treatment"], cfg["primary"]["control"]

    def compare(ta, ca, key="capacity_503_share", num="n_capacity_503", den="n_offered"):
        d = [blocks[b][ta][key] - blocks[b][ca][key] for b in valid]
        pos, neg = sum(x > 0 for x in d), sum(x < 0 for x in d)
        return {**stats.mean_ci(d), "sign_flip_p": stats.sign_flip_test(d, seed=11), "n_pos": pos, "n_neg": neg,
                "n_ties": len(d) - pos - neg, "sign_test_p": stats.sign_test(pos, neg),
                "pooled": stats.cluster_bootstrap([(blocks[b][ta][num], blocks[b][ta][den], blocks[b][ca][num],
                                                    blocks[b][ca][den]) for b in valid], seed=11)}

    prim = compare(t_arm, c_arm)
    alpha = cfg["primary"]["alpha"]
    if not valid:
        decision = "no valid blocks"
    elif prim["sign_flip_p"] is not None and prim["sign_flip_p"] < alpha and prim["mean"] > 0:
        decision = "replicated: R3 > R1"
    elif prim["sign_flip_p"] is not None and prim["sign_flip_p"] < alpha and prim["mean"] < 0:
        decision = "reversed: R3 < R1"
    else:
        decision = "not replicated"
    practically_null = bool(prim.get("ci95") and prim["ci95"][1] < cfg.get("practical_null_rd", 0.001))
    per_arm = {a: {"between_trial_sd": float(np.std([blocks[b][a]["capacity_503_share"] for b in valid], ddof=1))
                   if len(valid) > 1 else None,
                   "trials_with_any_capacity_503": sum(blocks[b][a]["n_capacity_503"] > 0 for b in valid),
                   **{k: _q([blocks[b][a][k] for b in valid], 0.5) for k in ("capacity_503_share", "throttle_share",
                                                                               "transport_share", "other_provider_share",
                                                                               "success_share", "output_tokens_mean")},
                   "ttft_p50_ms_median_over_trials": _q([blocks[b][a]["ttft_ms"][0.5] for b in valid], 0.5),
                   "ttft_p95_ms_median_over_trials": _q([blocks[b][a]["ttft_ms"][0.95] for b in valid], 0.5),
                   "ttft_p99_ms_median_over_trials": _q([blocks[b][a]["ttft_ms"][0.99] for b in valid], 0.5),
                   "e2e_p50_ms_median_over_trials": _q([blocks[b][a]["e2e_ms"][0.5] for b in valid], 0.5),
                   "nominal_reached_median": _q([blocks[b][a]["nominal_reached_admitted"] for b in valid], 0.5),
                   "sentinel_capacity_503": sum(blocks[b][a]["sentinel"]["n_capacity_503"] for b in valid)}
               for a in arms}
    secondary = {
        "R2_vs_R1": compare("R2", "R1") if "R2" in arms else None,
        "R3_vs_R2": compare("R3", "R2") if "R2" in arms else None,
        "trend_R1_R2_R3": page_trend_test([[blocks[b][a]["capacity_503_share"] for a in arms] for b in valid], seed=12),
        "any_503_R3_vs_R1": compare(t_arm, c_arm, key="any_503_share", num="n_capacity_503", den="n_offered"),
        "reached_denominator_R3_vs_R1": compare(t_arm, c_arm, key="capacity_503_share_reached", num="n_capacity_503",
                                                den="n_reached"),
        "throttle_R3_vs_R1": compare(t_arm, c_arm, key="throttle_share", num="n_throttle_429", den="n_offered"),
    }
    return {"label": "E1-R confirmatory (pre-registered)", "max_tokens": dict(cfg["arms"]), "n_trials": len(rows), "n_complete_blocks": len(complete),
            "n_valid_blocks": len(valid), "invalid_blocks": [b for b in complete if any(blocks[b][a]["flags"] for a in arms)],
            "invalid_by_arm": {a: sum(bool(blocks[b][a]["flags"]) for b in complete) for a in arms},
            "valid_blocks": valid, "primary": {"comparison": f"{t_arm} - {c_arm}", **prim, "decision": decision,
                                                "practically_null_below_0.1pp": practically_null},
            "secondary": secondary, "per_arm": per_arm, "trials": rows}


# ---------------------------------------------------------------------------
# E2 pilot: foreground A vs background condition
# ---------------------------------------------------------------------------
def e2_window_summary(a_events: list[dict], fire_at: float, *, slo_ttft_ms: float, slo_e2e_ms: float,
                      pre_s: float = 30.0, post_s: float = 30.0) -> dict:
    """A's requests split into baseline (started fire-pre_s..fire) and exposed (fire..fire+post_s)."""
    def seg(lo, hi):
        xs = [e for e in a_events if lo <= e["start_ts"] - fire_at < hi]
        n = len(xs)
        c = defaultdict(int)
        for e in xs:
            c[classify(e)] += 1
        ok = [e for e in xs if e.get("success")]
        good = [e for e in ok if (e.get("ttft_ms") or 1e18) <= slo_ttft_ms and (e.get("e2e_ms") or 1e18) <= slo_e2e_ms]
        return {"n": n, "capacity_503": c["capacity_503"], "throttle_429": c["throttle_429"], "transport": c["transport"],
                "other_prov": c["other_prov"], "success_share": len(ok) / n if n else None,
                "slo_goodput_share": len(good) / n if n else None,
                "ttft_p50_ms": _q([e.get("ttft_ms") for e in ok], 0.5), "ttft_p95_ms": _q([e.get("ttft_ms") for e in ok], 0.95),
                "e2e_p50_ms": _q([e.get("e2e_ms") for e in ok], 0.5), "e2e_p95_ms": _q([e.get("e2e_ms") for e in ok], 0.95)}
    return {"baseline": seg(-pre_s, 0.0), "exposed": seg(0.0, post_s), "after": seg(post_s, 1e9)}


def e2_analyze(windows: list[dict], a_events: list[dict], b_events: list[dict], *, slo_ttft_ms: float = 2000.0,
               slo_e2e_ms: float = 5000.0) -> dict:
    a_by, b_by = defaultdict(list), defaultdict(list)
    for e in a_events:
        a_by[e["window_id"]].append(e)
    for e in b_events:
        b_by[e["window_id"]].append(e)
    rows = {}
    for w in windows:
        s = e2_window_summary(a_by[w["window_id"]], w["fire_at"], slo_ttft_ms=slo_ttft_ms, slo_e2e_ms=slo_e2e_ms)
        s["B"] = trial_summary(b_by[w["window_id"]], "background") if b_by[w["window_id"]] else None
        rows[w["window_id"]] = {"block": w["block"], "condition": w["condition"], **s}
    conds = sorted({r["condition"] for r in rows.values()})
    blocks = defaultdict(dict)
    for r in rows.values():
        blocks[r["block"]][r["condition"]] = r
    per_cond = {}
    for c in conds:
        xs = [blocks[b][c] for b in sorted(blocks) if c in blocks[b]]
        ex = [x["exposed"] for x in xs]
        per_cond[c] = {
            "windows": len(xs),
            "A_exposed_capacity_503": sum(x["capacity_503"] for x in ex), "A_exposed_n": sum(x["n"] for x in ex),
            "A_exposed_throttle_429": sum(x["throttle_429"] for x in ex),
            "A_exposed_ttft_p50_ms": [x["ttft_p50_ms"] for x in ex], "A_exposed_ttft_p95_ms": [x["ttft_p95_ms"] for x in ex],
            "A_exposed_minus_baseline_ttft_p50_ms": [(x["exposed"]["ttft_p50_ms"] or np.nan) - (x["baseline"]["ttft_p50_ms"] or np.nan)
                                                      for x in xs],
            "A_exposed_goodput": [x["slo_goodput_share"] for x in ex],
            "B_capacity_503": sum((x["B"] or {}).get("n_capacity_503", 0) for x in xs),
            "B_offered": sum((x["B"] or {}).get("n_offered", 0) for x in xs)}
    paired = {}
    for c in conds:
        if c == "B0":
            continue
        d = [blocks[b][c]["exposed"]["ttft_p50_ms"] - blocks[b]["B0"]["exposed"]["ttft_p50_ms"] for b in sorted(blocks)
             if c in blocks[b] and "B0" in blocks[b] and blocks[b][c]["exposed"]["ttft_p50_ms"] is not None
             and blocks[b]["B0"]["exposed"]["ttft_p50_ms"] is not None]
        paired[f"{c}_minus_B0_A_ttft_p50_ms"] = stats.mean_ci(d)
    interpretation = ("request-level only" if all(per_cond[c]["A_exposed_capacity_503"] == 0 for c in conds)
                      and any(per_cond[c]["B_capacity_503"] > 0 for c in conds) else
                      "foreground affected (pilot; not confirmatory)" if any(per_cond[c]["A_exposed_capacity_503"] > 0
                                                                             for c in conds if c != "B0") else "no 503 in A or B")
    late = [e["dispatch_lateness_s"] for e in a_events if e.get("dispatch_lateness_s") is not None]
    feasibility = {
        "A_events_with_background_fields": sum(1 for e in a_events if e.get("role") != "foreground" or "condition" in e),
        "A_dispatch_lateness_p99_s": _q(late, 0.99), "A_lateness_ok": (_q(late, 0.99) or 0.0) < 0.05,
        "windows_with_any_429": [wid for wid, r in rows.items()
                                 if any(r[s]["throttle_429"] for s in ("baseline", "exposed", "after"))
                                 or (r["B"] or {}).get("n_throttle_429")],
    }
    return {"label": "E2 pilot (feasibility / variance; NOT confirmatory)", "feasibility": feasibility,
            "per_condition": per_cond, "paired_vs_B0": paired, "descriptive_reading": interpretation, "windows": rows}


# ---------------------------------------------------------------------------
# E1-D: which explanation fits the 503 counts better (cross-validated by replicate)
# ---------------------------------------------------------------------------
def _logit_fit(X: np.ndarray, k: np.ndarray, n: np.ndarray, iters: int = 100, ridge: float = 1e-6) -> np.ndarray:
    b = np.zeros(X.shape[1])
    for _ in range(iters):
        eta = np.clip(X @ b, -30, 30)
        p = 1 / (1 + np.exp(-eta))
        w = n * p * (1 - p) + 1e-12
        g = X.T @ (k - n * p) - ridge * b
        H = X.T @ (X * w[:, None]) + ridge * np.eye(X.shape[1])
        step = np.linalg.solve(H, g)
        b += step
        if np.max(np.abs(step)) < 1e-9:
            break
    return b


def _binom_ll(b, X, k, n):
    p = np.clip(1 / (1 + np.exp(-np.clip(X @ b, -30, 30))), 1e-12, 1 - 1e-12)
    return float((k * np.log(p) + (n - k) * np.log(1 - p)).sum())


E1D_MODELS = {
    "intercept": lambda m, n, r: [np.ones_like(m)],
    "max_tokens": lambda m, n, r: [np.ones_like(m), np.log(m)],
    "concurrency": lambda m, n, r: [np.ones_like(m), np.log(n)],
    "nominal_total": lambda m, n, r: [np.ones_like(m), np.log(r)],
    "max_tokens+concurrency": lambda m, n, r: [np.ones_like(m), np.log(m), np.log(n)],
    "interaction": lambda m, n, r: [np.ones_like(m), np.log(m), np.log(n), np.log(m) * np.log(n)],
}


def e1d_analyze(trial_rows: list[dict]) -> dict:
    """trial_rows: {rep, n, max_tokens, nominal, n_capacity_503, n_offered}. Leave-one-replicate-out
    predictive log-likelihood per model (higher is better), plus in-sample quasi-dispersion."""
    reps = sorted({r["rep"] for r in trial_rows})
    m = np.array([r["max_tokens"] for r in trial_rows], float)
    n_c = np.array([r["n"] for r in trial_rows], float)
    nom = np.array([r["nominal"] for r in trial_rows], float)
    k = np.array([r["n_capacity_503"] for r in trial_rows], float)
    nn = np.array([r["n_offered"] for r in trial_rows], float)
    rep = np.array([r["rep"] for r in trial_rows])
    out = {}
    for name, f in E1D_MODELS.items():
        X = np.column_stack(f(m, n_c, nom))
        cv = 0.0
        for r in reps:
            tr, te = rep != r, rep == r
            b = _logit_fit(X[tr], k[tr], nn[tr])
            cv += _binom_ll(b, X[te], k[te], nn[te])
        b = _logit_fit(X, k, nn)
        p = 1 / (1 + np.exp(-np.clip(X @ b, -30, 30)))
        pearson = float((((k - nn * p) ** 2) / (nn * p * (1 - p) + 1e-12)).sum() / max(1, len(k) - X.shape[1]))
        out[name] = {"cv_loglik": cv, "coef": b.tolist(), "quasi_dispersion": pearson}
    best = max(out, key=lambda x: out[x]["cv_loglik"])
    return {"label": "E1-D (descriptive model comparison; no mechanism inferred)", "models": out, "best_cv": best,
            "n_trials": len(trial_rows), "reps": reps}


# ---------------------------------------------------------------------------
# E1-S: temporal structure
# ---------------------------------------------------------------------------
def e1s_run_summary(events: list[dict], *, pressure_start: float, pressure_end: float, bin_s: float = 1.0) -> dict:
    xs = sorted(events, key=lambda e: e["start_ts"])
    cap = [e for e in xs if classify(e) == "capacity_503"]
    horizon = max([e["start_ts"] for e in xs], default=pressure_end) - pressure_start
    nb = max(1, int(math.ceil(horizon / bin_s)) + 1)
    counts, offered = np.zeros(nb), np.zeros(nb)
    for e in xs:
        i = int((e["start_ts"] - pressure_start) // bin_s)
        if 0 <= i < nb:
            offered[i] += 1
            counts[i] += classify(e) == "capacity_503"
    acf = {}
    c = counts - counts.mean()
    for lag in (1, 2, 5, 10):
        acf[lag] = float((c[:-lag] * c[lag:]).sum() / (c * c).sum()) if (c * c).sum() > 0 and lag < nb else None
    after = [e for e in cap if e["start_ts"] >= pressure_end]
    return {"n": len(xs), "n_capacity_503": len(cap),
            "time_to_first_503_s": (cap[0]["start_ts"] - pressure_start) if cap else None,
            "last_503_after_pressure_end_s": (after[-1]["start_ts"] - pressure_end) if after else None,
            "bin_s": bin_s, "per_bin_503": counts.tolist(), "per_bin_offered": offered.tolist(),
            "dispersion_index_bins": stats.dispersion_index(counts.astype(int), offered.astype(int)), "acf": acf,
            "ttft_p50_ms_by_10s": [_q([e.get("ttft_ms") for e in xs if e.get("success") and
                                        j * 10 <= e["start_ts"] - pressure_start < (j + 1) * 10], 0.5)
                                    for j in range(int(math.ceil(horizon / 10)) + 1)]}


# ---------------------------------------------------------------------------
def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.open(encoding="utf-8")] if p.exists() else []


def main(argv: list[str]) -> int:  # pragma: no cover - CLI
    import yaml

    from slc.paths import CONFIG_DIR

    what, run_dir = argv[0], Path(argv[1])
    if what == "e1r":
        cfg = yaml.safe_load((CONFIG_DIR / "capacity_e1r.yaml").read_text())
        res = e1r_analyze(_jsonl(run_dir / "trials.jsonl"), _jsonl(run_dir / "requests.jsonl"), cfg)
    elif what == "e2p":
        res = e2_analyze(_jsonl(run_dir / "windows.jsonl"), _jsonl(run_dir / "foreground.jsonl"), _jsonl(run_dir / "background.jsonl"))
    elif what == "e1d":
        res = e1d_analyze(_jsonl(run_dir / "trial_rows.jsonl"))
    else:
        raise SystemExit("e1s: call e1s_run_summary per run from the E1-S runner")
    (run_dir / "analysis.json").write_text(json.dumps(res, indent=1, default=str) + "\n")
    print(json.dumps({k: v for k, v in res.items() if k not in ("trials", "windows")}, indent=1, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
