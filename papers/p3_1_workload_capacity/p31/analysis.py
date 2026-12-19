"""P3.1 summaries and pre-registered statistics (docs/PREREGISTRATION.md). Pure functions; tested on synthetic data.

    python -m p31.analysis [RUN_DIR]       # writes experiments/summaries/p3_1_analysis.json

Unit: the session (condition c = workload x load level, block b). Session statistic: log median TTFT of the steady
measurement phase (also TPOT and e2e). Temporal variability of a condition = tau_c, the between-session SD of the
log median after subtracting the within-session sampling variance (request bootstrap):
    tau_c^2 = max(0, var_b(y_cb) - mean_b(v_cb)).
Uncertainty: delete-one-block jackknife over the 6 blocks (jointly for all conditions), 95% CI = est +- t(0.975, 5) SE.
A with-replacement block bootstrap was rejected during synthetic validation: with 6 blocks it repeats sessions,
which shrinks between-session SDs and shifts intervals downward. With 6 blocks the intervals are coarse and are
reported as such, never as exact.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

import numpy as np

from p31 import paths
from p31.design import LEVELS, conditions
from p31.sweep import step_summary
from p31.workload import WORKLOADS
from p3.analysis import NY, boot_log_median, homogeneity_test, mann_whitney_p, spearman  # noqa: E402  (reused)

N_BOOT = 2000


def session_summary(events: list[dict], samples: list[dict], cfg: dict, sess: dict, des: dict) -> dict:
    w = sess["workload"]
    slo = cfg["workloads"][w]["slo"]
    pr = cfg["campaign"]["probe"]
    m = step_summary(events, samples, slo=slo, rate=des["rates_rps"][sess["condition"]], steady_s=des["measure_s"])
    p = step_summary(events, samples, slo=slo, rate=pr["rate_rps"], steady_s=pr["duration_s"], phase="probe")
    st = min((e["start_ts"] for e in events if e.get("start_ts")), default=None)
    out = {"measure": m, "probe": p}
    if st:
        loc = datetime.fromtimestamp(st, NY)
        out.update({"start_local": loc.isoformat(), "local_hour": loc.hour + loc.minute / 60,
                    "weekday_local": loc.strftime("%A"), "is_weekend_local": loc.weekday() >= 5,
                    "weekday_utc": datetime.fromtimestamp(st, timezone.utc).strftime("%A")})
    return out


# ---------------------------------------------------------------------------
# Session table
# ---------------------------------------------------------------------------
def _ok(ev, phase, key="ttft_ms"):
    return [e[key] for e in ev if e.get("phase") == phase and e.get("success") and e.get(key) is not None]


def session_table(rows: list[dict], events: dict[int, list[dict]], *, n_boot: int = 400, seed: int = 0) -> list[dict]:
    """One record per completed session with the log-median statistics and their sampling variances."""
    rng = np.random.default_rng(seed)
    out = []
    for r in rows:
        if r.get("status") != "completed" or r["index"] not in events:
            continue
        ev = events[r["index"]]
        rec = {k: r[k] for k in ("index", "block", "slot", "workload", "level", "condition", "probe_first", "start_ts")}
        rec["other_invocations"] = (r.get("isolation") or {}).get("other_invocations", 0) or 0
        rec["rescheduled"] = bool(r.get("rescheduled"))                         # amendment A4
        for key in ("ttft_ms", "tpot_ms", "e2e_ms"):
            for ph in ("measure", "probe"):
                x = _ok(ev, ph, key)
                b = boot_log_median(x, n_boot=n_boot, rng=rng) if len(x) >= 5 else None
                rec[f"{ph}_{key}_y"] = float(np.log(np.median(x))) if x else np.nan
                rec[f"{ph}_{key}_v"] = float(np.var(b)) if b is not None else np.nan
        m = r["summary"]["measure"]
        rec.update({"attainment": m["slo_attainment"], "goodput_ratio": (m["goodput_rps"] / m["rate"]) if m["rate"] else None,
                    "rate_429": (m["n_429"] / m["n_sent"]) if m["n_sent"] else None,
                    "rate_503": (m["n_503"] / m["n_sent"]) if m["n_sent"] else None,
                    "n_429": m["n_429"], "n_503": m["n_503"], "n_sent": m["n_sent"],
                    "ttft_list": _ok(ev, "measure"), "probe_ttft_list": _ok(ev, "probe"),
                    "slo_list": [float(e.get("_slo_met", False)) for e in ev if e.get("phase") == "measure" and not e.get("cap_skipped")]})
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Temporal variability
# ---------------------------------------------------------------------------
def tau(y: np.ndarray, v: np.ndarray) -> float:
    m = np.isfinite(y) & np.isfinite(v)
    if m.sum() < 3:
        return np.nan
    return float(np.sqrt(max(0.0, np.var(y[m], ddof=1) - np.mean(v[m]))))


def _cond_arrays(tab, c, ykey, vkey, blocks=None):
    rows = [t for t in tab if t["condition"] == c]
    if blocks is not None:
        by = {}
        for t in rows:
            by.setdefault(t["block"], []).append(t)
        rows = [t for b in blocks for t in by.get(b, [])]
    return np.array([t[ykey] for t in rows], float), np.array([t[vkey] for t in rows], float)


def taus(tab: list[dict], ykey="measure_ttft_ms_y", vkey="measure_ttft_ms_v", blocks=None) -> dict[str, float]:
    return {f"{w}-{lv}": tau(*_cond_arrays(tab, f"{w}-{lv}", ykey, vkey, blocks)) for w, lv in conditions()}


def adjusted_keys(tab: list[dict], key="ttft_ms") -> None:
    """Probe-adjusted statistic y' = y_measure - y_probe, variance v_measure + v_probe (in place)."""
    for t in tab:
        t[f"adj_{key}_y"] = t[f"measure_{key}_y"] - t[f"probe_{key}_y"]
        t[f"adj_{key}_v"] = t[f"measure_{key}_v"] + t[f"probe_{key}_v"]


T975_DF = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228}


def block_boot(tab: list[dict], fn, *, n: int = N_BOOT, seed: int = 1) -> dict:
    """Delete-one-block jackknife of fn(blocks) (jointly for all conditions): est, SE and est +- t(df=B-1) SE.
    (Name kept for call sites; n and seed are unused.)"""
    bl = sorted({t["block"] for t in tab})
    est = np.asarray(fn(bl), float)
    loo = [np.asarray(fn([b for b in bl if b != x]), float) for x in bl]
    loo = np.array([v for v in loo if np.all(np.isfinite(v))])
    B = len(loo)
    if B < 3:
        return {"est": est, "ci95": None, "se": None, "n_blocks": B}
    se = np.sqrt((B - 1) / B * np.sum((loo - loo.mean(axis=0)) ** 2, axis=0))
    t = T975_DF.get(B - 1, 1.96)
    lo, hi = est - t * se, est + t * se
    return {"est": est, "ci95": [lo.tolist() if np.ndim(lo) else float(lo), hi.tolist() if np.ndim(hi) else float(hi)],
            "se": se.tolist() if np.ndim(se) else float(se), "n_blocks": B, "method": "delete-one-block jackknife, t(B-1)"}


def common_factor(tab: list[dict], ykey: str, window_s: float = 3600) -> None:
    """Time-local common temporal factor for each session: mean deviation (from own-condition mean) of the
    sessions of OTHER workloads within +-window_s/2 (fallback: same block). Stored as t['f_<ykey>']."""
    means = {}
    for t in tab:
        means.setdefault(t["condition"], []).append(t[ykey])
    means = {c: np.nanmean(v) for c, v in means.items()}
    for t in tab:
        t["_d"] = t[ykey] - means[t["condition"]]
    for t in tab:
        near = [u["_d"] for u in tab if u["workload"] != t["workload"] and abs(u["start_ts"] - t["start_ts"]) <= window_s / 2
                and np.isfinite(u["_d"])]
        if not near:
            near = [u["_d"] for u in tab if u["workload"] != t["workload"] and u["block"] == t["block"] and np.isfinite(u["_d"])]
        t[f"f_{ykey}"] = float(np.mean(near)) if near else np.nan


def sensitivity(tab: list[dict], ykey: str, blocks=None) -> dict[str, float]:
    """beta_c: slope of a condition's deviations on the common factor (temporal sensitivity)."""
    out = {}
    for w, lv in conditions():
        c = f"{w}-{lv}"
        rows = [t for t in tab if t["condition"] == c]
        if blocks is not None:
            by = {}
            for t in rows:
                by.setdefault(t["block"], []).append(t)
            rows = [t for b in blocks for t in by.get(b, [])]
        d = np.array([t["_d"] for t in rows], float)
        f = np.array([t[f"f_{ykey}"] for t in rows], float)
        m = np.isfinite(d) & np.isfinite(f)
        out[c] = float(np.cov(d[m], f[m])[0, 1] / np.var(f[m], ddof=1)) if m.sum() >= 3 and np.var(f[m]) > 0 else np.nan
    return out


# ---------------------------------------------------------------------------
# False regressions (A/A within condition) and positive controls
# ---------------------------------------------------------------------------
def aa_condition(tab: list[dict], c: str, *, inject: float = 0.0, thr: float = 0.05, rng=None, blocks=None) -> dict:
    """Detectors on all pairs of sessions of condition c. inject > 0 multiplies session j's measured TTFT
    (synthetic positive control; labelled synthetic)."""
    rng = rng or np.random.default_rng(0)
    rows = sorted([t for t in tab if t["condition"] == c], key=lambda t: t["start_ts"])
    if blocks is not None:
        rows = [t for b in blocks for t in rows if t["block"] == b]
    flags = {k: [] for k in ("N1", "N2", "N3", "C2")}
    bm = [boot_log_median(t["ttft_list"], n_boot=300, rng=rng) for t in rows]
    bp = [boot_log_median(t["probe_ttft_list"], n_boot=300, rng=rng) if len(t["probe_ttft_list"]) >= 5 else None for t in rows]
    for i, j in combinations(range(len(rows)), 2):
        if rows[i]["index"] == rows[j]["index"]:
            continue                                         # same session drawn twice by the block bootstrap
        a, b = rows[i]["ttft_list"], [x * (1 + inject) for x in rows[j]["ttft_list"]]
        if len(a) < 5 or len(b) < 5:
            continue
        sh = np.log1p(inject)
        flags["N1"].append(mann_whitney_p(a, b) < 0.05)
        flags["N2"].append(abs(np.median(b) / np.median(a) - 1) > thr)
        d = (bm[j] + sh) - bm[i]
        flags["N3"].append(not (np.percentile(d, 2.5) <= 0 <= np.percentile(d, 97.5)))
        if bp[i] is not None and bp[j] is not None:
            did = ((bm[j] + sh) - bp[j]) - (bm[i] - bp[i])
            flags["C2"].append(not (np.percentile(did, 2.5) <= 0 <= np.percentile(did, 97.5)))
    return {k: (float(np.mean(v)) if v else np.nan, len(v)) for k, v in flags.items()}


def aa_by_level(tab: list[dict], inject: float = 0.0, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    out = {}
    for lv in LEVELS:
        acc = {k: [0.0, 0] for k in ("N1", "N2", "N3", "C2")}
        for w in WORKLOADS:
            r = aa_condition(tab, f"{w}-{lv}", inject=inject, rng=rng)
            for k, (rate, n) in r.items():
                if n:
                    acc[k][0] += rate * n
                    acc[k][1] += n
        out[lv] = {k: (s / n if n else None) for k, (s, n) in acc.items()} | {"pairs": acc["N3"][1]}
    return out


# ---------------------------------------------------------------------------
# Order effects
# ---------------------------------------------------------------------------
def order_effects(tab: list[dict], ykey="measure_ttft_ms_y", seed: int = 0) -> dict:
    conds = sorted({t["condition"] for t in tab})

    def probe_pos(blocks, key):
        diffs = []
        for c in conds:
            rows = [t for b in blocks for t in tab if t["condition"] == c and t["block"] == b]
            f = [t[key] for t in rows if t["probe_first"] and np.isfinite(t[key])]
            l_ = [t[key] for t in rows if not t["probe_first"] and np.isfinite(t[key])]
            if f and l_:
                diffs.append(np.mean(f) - np.mean(l_))
        return float(np.mean(diffs)) if diffs else np.nan

    means = {c: np.nanmean([t[ykey] for t in tab if t["condition"] == c]) for c in conds}
    for t in tab:
        t["_r0"] = t[ykey] - means[t["condition"]]
    blk = {b: np.nanmean([t["_r0"] for t in tab if t["block"] == b]) for b in {t["block"] for t in tab}}
    for t in tab:
        t["_res"] = t["_r0"] - blk[t["block"]]
    res = [t["_res"] for t in tab if np.isfinite(t["_res"])]
    slot = [t["slot"] for t in tab if np.isfinite(t["_res"])]
    rho = spearman(slot, res)
    rng = np.random.default_rng(seed)
    null = []
    for _ in range(2000):
        perm = []
        for b in sorted({t["block"] for t in tab}):
            ss = [t["slot"] for t in tab if t["block"] == b and np.isfinite(t["_res"])]
            perm += list(rng.permutation(ss))
        null.append(spearman(perm, res) or 0.0)
    bysort = sorted(tab, key=lambda t: t["start_ts"])
    prev = {}
    for a, b in zip(bysort, bysort[1:]):
        prev[b["index"]] = a["level"]
    after_heavy = [t["_res"] for t in tab if prev.get(t["index"]) == "heavy" and np.isfinite(t["_res"])]
    after_other = [t["_res"] for t in tab if prev.get(t["index"]) in ("light", "medium") and np.isfinite(t["_res"])]
    pm, pp = block_boot(tab, lambda b: probe_pos(b, ykey)), block_boot(tab, lambda b: probe_pos(b, "probe_ttft_ms_y"))
    return {"probe_first_minus_last_measure_log": {"est": float(pm["est"]), "ci95": pm["ci95"]},
            "probe_first_minus_last_probe_log": {"est": float(pp["est"]), "ci95": pp["ci95"]},
            "slot_position_spearman": {"rho": rho, "p": float((1 + sum(abs(x) >= abs(rho or 0) for x in null)) / (1 + len(null)))},
            "carryover_after_heavy_minus_other_log": {"est": float(np.mean(after_heavy) - np.mean(after_other)) if after_heavy and after_other else None,
                                                      "n_after_heavy": len(after_heavy), "n_after_other": len(after_other)}}


# ---------------------------------------------------------------------------
# Main analysis
# ---------------------------------------------------------------------------
def _pct(x):
    return float(np.expm1(x) * 100) if x is not None and np.isfinite(x) else None


def steady_events(rows: list[dict], events: dict[int, list[dict]], cfg: dict, e2e_p95_ms: dict) -> dict[int, list[dict]]:
    """Amendment A1 sensitivity: drop measurement requests scheduled before ramp end + E2E_p95(W) (concurrency settling)."""
    c = cfg["campaign"]
    out = {}
    for r in rows:
        if r["index"] not in events:
            continue
        off = c["offsets"]["probe_first" if r["probe_first"] else "probe_last"]["measure"]
        cut = off + c["ramp_s"] + (e2e_p95_ms.get(r["workload"]) or 0.0) / 1000
        out[r["index"]] = [e for e in events[r["index"]] if e.get("phase") != "measure" or e.get("t", 0) >= cut]
    return out


def analyze(rows: list[dict], events: dict[int, list[dict]], cfg: dict, *, n_boot: int = N_BOOT,
            e2e_p95_ms: dict | None = None) -> dict:
    tab = session_table(rows, events)
    out = {"sessions": {"scheduled": len(rows), "completed": len(tab),
                        "missed": sum(r["status"] == "missed" for r in rows), "aborted": sum(r["status"] == "aborted" for r in rows),
                        "crashed": sum(r["status"] == "crashed" for r in rows),
                        "with_other_traffic": sum(1 for t in tab if t["other_invocations"] > 0),
                        "rescheduled_completed": sum(1 for t in tab if t.get("rescheduled"))}}
    if len(tab) < 24:
        out["note"] = "fewer than 24 completed sessions: analyses not run"
        return out
    for key in ("ttft_ms", "tpot_ms", "e2e_ms"):
        adjusted_keys(tab, key)
    yk, vk = "measure_ttft_ms_y", "measure_ttft_ms_v"
    tau_raw = block_boot(tab, lambda b: np.array(list(taus(tab, yk, vk, b).values())), n=n_boot)
    names = [f"{w}-{lv}" for w, lv in conditions()]
    out["tau_ttft_pct"] = {c: {"est": _pct(tau_raw["est"][i]) if isinstance(tau_raw["est"], np.ndarray) else None,
                               "ci95": [_pct(tau_raw["ci95"][0][i]), _pct(tau_raw["ci95"][1][i])] if tau_raw["ci95"] else None}
                           for i, c in enumerate(names)}
    for key in ("tpot_ms", "e2e_ms"):
        out[f"tau_{key}_pct"] = {c: _pct(v) for c, v in taus(tab, f"measure_{key}_y", f"measure_{key}_v").items()}
    out["homogeneity_ttft"] = {c: homogeneity_test([t["ttft_list"] for t in tab if t["condition"] == c], n_resamples=2000)
                               for c in names}

    # RQ1: amplification heavy vs light, per workload and pooled
    def amp(b):
        t_ = taus(tab, yk, vk, b)
        d = [t_[f"{w}-heavy"] - t_[f"{w}-light"] for w in WORKLOADS]
        return np.array(d + [np.nanmean(d)])
    a = block_boot(tab, amp, n=n_boot)
    out["RQ1_amplification_heavy_minus_light_log"] = {
        k: {"est": float(a["est"][i]), "ci95": [float(a["ci95"][0][i]), float(a["ci95"][1][i])] if a["ci95"] else None}
        for i, k in enumerate(list(WORKLOADS) + ["pooled"])}
    common_factor(tab, yk)
    sens = block_boot(tab, lambda b: np.array(list(sensitivity(tab, yk, b).values())), n=n_boot)
    out["sensitivity_beta"] = {c: {"est": float(sens["est"][i]),
                                   "ci95": [float(sens["ci95"][0][i]), float(sens["ci95"][1][i])] if sens["ci95"] else None}
                               for i, c in enumerate(names)}

    # RQ2: workload contrasts (mean tau over load levels)
    def contrasts(b):
        t_ = taus(tab, yk, vk, b)
        wt = {w: np.nanmean([t_[f"{w}-{lv}"] for lv in LEVELS]) for w in WORKLOADS}
        return np.array([wt["W2"] - wt["W3"], (wt["W2"] + wt["W4"] - wt["W1"] - wt["W3"]) / 2,
                         (wt["W3"] + wt["W4"] - wt["W1"] - wt["W2"]) / 2])
    cr = block_boot(tab, contrasts, n=n_boot)
    out["RQ2_workload_contrasts_log"] = {k: {"est": float(cr["est"][i]), "ci95": [float(cr["ci95"][0][i]), float(cr["ci95"][1][i])] if cr["ci95"] else None}
                                         for i, k in enumerate(("input_heavy_W2_minus_output_heavy_W3", "long_minus_short_input",
                                                                "long_minus_short_output"))}

    # RQ3: SLO attainment, goodput and throttling across sessions of the same condition
    out["RQ3"] = {}
    for c in names:
        rows_c = [t for t in tab if t["condition"] == c]
        att = [t["attainment"] for t in rows_c if t["attainment"] is not None]
        gp = [t["goodput_ratio"] for t in rows_c if t["goodput_ratio"] is not None]
        r429 = [t["rate_429"] or 0 for t in rows_c]
        n429 = [t["n_429"] for t in rows_c]
        out["RQ3"][c] = {"attainment_range": [min(att), max(att)] if att else None,
                         "goodput_ratio_range": [min(gp), max(gp)] if gp else None,
                         "rate_429_range": [min(r429), max(r429)], "sessions_with_429": sum(1 for x in n429 if x),
                         "dispersion_429": float(np.var(n429, ddof=1) / np.mean(n429)) if np.mean(n429) > 0 else None,
                         "homogeneity_attainment": homogeneity_test([t["slo_list"] for t in rows_c], stat=np.mean, n_resamples=2000)
                         if all(t["slo_list"] for t in rows_c) else None}

    heavy = [c for c in names if c.endswith("heavy")]
    ps = [(c, (out["RQ3"][c]["homogeneity_attainment"] or {}).get("p")) for c in heavy]
    out["RQ3_holm_heavy_attainment"] = holm([p for _, p in ps if p is not None], [c for c, p in ps if p is not None])

    # RQ4 / RQ5: false regressions, positive controls (synthetic injection), calibration, order
    out["RQ4_false_regressions_by_level"] = aa_by_level(tab)
    out["RQ4_positive_controls_synthetic"] = {str(d): aa_by_level(tab, inject=d) for d in (0.05, 0.10, 0.20)}
    out["RQ5_detector_total_error"] = {          # pre-registered: false-flag rate + (1 - flag rate at +10% injected)
        lv: {k: (out["RQ4_false_regressions_by_level"][lv][k] + 1 - out["RQ4_positive_controls_synthetic"]["0.1"][lv][k])
             if out["RQ4_false_regressions_by_level"][lv][k] is not None and out["RQ4_positive_controls_synthetic"]["0.1"][lv][k] is not None
             else None for k in ("N1", "N2", "N3", "C2")} for lv in LEVELS}
    tau_adj = taus(tab, "adj_ttft_ms_y", "adj_ttft_ms_v")
    out["RQ5_raw_vs_adjusted_tau_pct"] = {c: {"raw": _pct(taus(tab, yk, vk)[c]), "adjusted": _pct(tau_adj[c])} for c in names}
    out["RQ5_order_effects"] = order_effects(tab)
    clean = [t for t in tab if t["other_invocations"] == 0]
    out["sensitivity_excluding_other_traffic"] = {"n_sessions": len(clean),
                                                  "tau_ttft_pct": {c: _pct(v) for c, v in taus(clean, yk, vk).items()}}
    if any(t.get("rescheduled") for t in tab):                                 # amendment A4: on-schedule sessions only
        on = [t for t in tab if not t.get("rescheduled")]
        bl = sorted({t["block"] for t in on})
        a4 = block_boot(on, lambda b: np.array([taus(on, yk, vk, b)[f"{w}-heavy"] - taus(on, yk, vk, b)[f"{w}-light"]
                                                for w in WORKLOADS]), n=n_boot)
        out["sensitivity_on_schedule_only"] = {
            "n_sessions": len(on), "blocks": bl, "tau_ttft_pct": {c: _pct(v) for c, v in taus(on, yk, vk).items()},
            "RQ1_amplification_log": {w: {"est": float(a4["est"][i]),
                                          "ci95": [float(a4["ci95"][0][i]), float(a4["ci95"][1][i])] if a4["ci95"] else None}
                                      for i, w in enumerate(WORKLOADS)}}
    if e2e_p95_ms:                                                              # amendment A1: steady part only
        st = session_table(rows, steady_events(rows, events, cfg, e2e_p95_ms))
        a2 = block_boot(st, lambda b: np.array([taus(st, yk, vk, b)[f"{w}-heavy"] - taus(st, yk, vk, b)[f"{w}-light"]
                                                for w in WORKLOADS]), n=n_boot)
        out["sensitivity_steady_only"] = {
            "cut_e2e_p95_ms": e2e_p95_ms, "tau_ttft_pct": {c: _pct(v) for c, v in taus(st, yk, vk).items()},
            "RQ1_amplification_log": {w: {"est": float(a2["est"][i]),
                                          "ci95": [float(a2["ci95"][0][i]), float(a2["ci95"][1][i])] if a2["ci95"] else None}
                                      for i, w in enumerate(WORKLOADS)}}
    out["series"] = [{k: t[k] for k in ("index", "block", "slot", "condition", "workload", "level", "probe_first", "start_ts",
                                        "measure_ttft_ms_y", "probe_ttft_ms_y", "measure_tpot_ms_y", "measure_e2e_ms_y",
                                        "attainment", "goodput_ratio", "rate_429", "rate_503", "other_invocations")} for t in tab]
    return out


def holm(pvals: list[float], labels: list[str], alpha: float = 0.05) -> dict:
    """Holm step-down: {label: {p, p_adj, reject}}."""
    order = np.argsort(pvals)
    m, out, run_max = len(pvals), {}, 0.0
    for rank, i in enumerate(order):
        run_max = max(run_max, min(1.0, (m - rank) * pvals[i]))
        out[labels[i]] = {"p": float(pvals[i]), "p_adj": float(run_max), "reject": run_max < alpha}
    return out


def load_run(run: Path) -> tuple[list[dict], dict[int, list[dict]], dict]:
    from p31.runner import _jsonl

    last: dict[int, dict] = {}
    for r in _jsonl(run / "sessions.jsonl"):                                  # latest record per session (A4 reruns
        last[r["index"]] = r                                                    # supersede the blocked/missed record)
    rows = [last[i] for i in sorted(last)]
    iso = {r["index"]: r for r in _jsonl(run / "isolation.jsonl")}
    ev = {}
    for r in rows:
        r["isolation"] = iso.get(r["index"])
        p = run / "sessions" / f"s{r['index']:02d}.requests.jsonl"
        if r["status"] == "completed" and p.exists():
            ev[r["index"]] = [json.loads(x) for x in p.open()]
    des = json.loads((run / "frozen_design.json").read_text()) if (run / "frozen_design.json").exists() else {}
    return rows, ev, des


def mark_slo(events: dict[int, list[dict]], rows: list[dict], cfg: dict) -> None:
    from p3.analysis import slo_met

    wl = {r["index"]: r["workload"] for r in rows}
    for i, ev in events.items():
        slo = cfg["workloads"][wl[i]]["slo"]
        for e in ev:
            e["_slo_met"] = slo_met(e, slo)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    from p31.workload import load_config

    cfg = load_config()
    run = Path(argv[0]) if argv else paths.RUNS_DIR / "p3_1"
    rows, ev, _ = load_run(run)
    mark_slo(ev, rows, cfg)
    fd = run / "frozen_design.json"
    adq = json.loads(fd.read_text()).get("adequacy", {}) if fd.exists() else {}
    e2e = {k.split("-")[0]: v["e2e_p95_ms"] for k, v in adq.get("per_condition", {}).items() if v.get("e2e_p95_ms")}
    res = analyze(rows, ev, cfg, e2e_p95_ms=e2e or None)
    paths.SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
    out = paths.SUMMARIES_DIR / "p3_1_analysis.json"
    out.write_text(json.dumps(res, indent=1, default=lambda x: x.tolist() if hasattr(x, "tolist") else str(x)))
    print(out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
