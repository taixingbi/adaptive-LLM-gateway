"""Window-2 (2026-12-05) analysis and figures from real Bedrock data.

Pre-declared outcome: paired (M_hi - M_lo) probe-throttle difference per delay
(e1l.cell_effects / e1l.verdict). Everything labelled EXPLORATORY was not
pre-declared: conditioner 503 rate and time to first token by arm, and the
CloudWatch comparison.

Usage: python -m slc.reservation.report_window2
"""

from __future__ import annotations

import json
import os
import statistics as st
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from slc.paths import REPO_ROOT
from slc.reservation import cw_monitor, e1l
from slc.reservation.ledger import ROOT, config

PLOTS = REPO_ROOT / "papers" / "safe_capacity_learning" / "experiments" / "plots" / "reservation" / "aws"
SUMMARY = REPO_ROOT / "papers" / "safe_capacity_learning" / "experiments" / "summaries" / "reservation" / "aws" / "window2_summary.json"

# Reference palette (dataviz skill, light mode): slot 1 blue, slot 2 orange; text inks; recessive grid.
CLIENT_ERRORS = ("EndpointConnectionError", "SSLError", "ConnectTimeoutError", "ReadTimeoutError")  # no server response
BLUE, ORANGE, INK, INK2, GRID = "#257de0", "#f47230", "#191919", "#666666", "#e6e6e6"


def _plt():
    os.environ.setdefault("MPLCONFIGDIR", str(PLOTS / ".mplconfig"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 9, "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2,
                         "ytick.color": INK2, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
                         "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
                         "savefig.dpi": 200, "savefig.bbox": "tight"})
    return plt


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def _q(xs: list[float], q: float) -> float | None:
    xs = sorted(xs)
    return xs[int(q * (len(xs) - 1))] if xs else None


def load() -> dict:
    ladder = {}
    for d in sorted((ROOT / "E1L_ladder_mp").glob("x*")):
        ladder[float(d.name[1:])] = {"trials": _jsonl(d / "trials.jsonl"), "requests": _jsonl(d / "requests.jsonl")}
    return {"ledger": json.loads((ROOT / "ledger.json").read_text()),
            "s3": json.loads((ROOT / "S3_dispatch_capability" / "summary.json").read_text()),
            "s3b": json.loads((ROOT / "S3b_dispatch_capability_mp" / "summary.json").read_text()),
            "ladder": ladder,
            "formal": {"trials": _jsonl(ROOT / "E1L_formal_mp" / "trials.jsonl"),
                       "requests": _jsonl(ROOT / "E1L_formal_mp" / "requests.jsonl")},
            "design": json.loads((ROOT / "e1l_design_mp.json").read_text()),
            "cw": _jsonl(ROOT / "CW_delay" / "observations.jsonl") + _jsonl(ROOT / "CW_delay" / "observations_mp.jsonl")}


# ---------------------------------------------------------------------------
# Analyses
# ---------------------------------------------------------------------------
def exploratory_by_arm(requests: list[dict]) -> dict:
    """Conditioner 503 share, throttle share and TTFT by (arm, delay). EXPLORATORY."""
    by: dict[tuple, list[dict]] = defaultdict(list)
    for e in requests:
        if e.get("role") == "conditioner":
            by[(e["arm"], str(e.get("delay")))].append(e)
    out = {}
    for (arm, dl), xs in sorted(by.items()):
        ok = [e for e in xs if e.get("success")]
        out[f"{arm}|{dl}"] = {
            "n": len(xs), "share_503": sum(e.get("error_code") == "ServiceUnavailableException" for e in xs) / len(xs),
            "share_throttled": sum(bool(e.get("throttled")) for e in xs) / len(xs),
            "share_client_conn_error": sum(e.get("error_code") in CLIENT_ERRORS for e in xs) / len(xs),
            "ttft_p50_ms": _q([e["ttft_ms"] for e in ok if e.get("ttft_ms")], 0.5),
            "ttft_p95_ms": _q([e["ttft_ms"] for e in ok if e.get("ttft_ms")], 0.95)}
    return out


def reached_reservation(requests: list[dict]) -> dict[str, float]:
    """Per trial: conditioner tokens (input + max_tokens) of requests that reached Bedrock and were
    admitted (no client-side connection error, not throttled). The executor's
    `conditioner_reserved_admitted` also counts requests that never connected."""
    out: dict[str, float] = defaultdict(float)
    for e in requests:
        if e.get("role") == "conditioner" and e.get("error_code") not in CLIENT_ERRORS and not e.get("throttled"):
            out[e["trial_id"]] += int(e.get("nominal_reservation") or 0)
    return dict(out)


def per_trial_503(trials_requests: list[dict]) -> dict[str, dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for e in trials_requests:
        if e.get("role") == "conditioner":
            by[e["trial_id"]].append(e)
    return {t: {"arm": xs[0]["arm"], "share_503": sum(e.get("error_code") == "ServiceUnavailableException" for e in xs) / len(xs),
                "ttft_p50_ms": _q([e["ttft_ms"] for e in xs if e.get("ttft_ms")], 0.5)} for t, xs in by.items()}


def paired_503(trials_503: dict[str, dict]) -> dict:
    """Paired (M_hi - M_lo) 503 share by (delay, rep) trial id stem. EXPLORATORY."""
    pairs: dict[str, dict] = defaultdict(dict)
    for tid, v in trials_503.items():
        pairs[tid.rsplit("-", 1)[0]][v["arm"]] = v["share_503"]
    diffs = [p["M_hi"] - p["M_lo"] for p in pairs.values() if "M_hi" in p and "M_lo" in p]
    if len(diffs) < 2:
        return {"n_pairs": len(diffs), "diffs": diffs}
    m, sd = st.mean(diffs), st.stdev(diffs)
    half = e1l.T_975.get(len(diffs) - 1, 1.96) * sd / len(diffs) ** 0.5
    pos, neg = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
    return {"n_pairs": len(diffs), "mean": m, "sd": sd, "ci95": (m - half, m + half),
            "n_pairs_hi_gt_lo": pos, "n_pairs_lo_gt_hi": neg, "sign_test_p_two_sided": sign_test(pos, neg)}


def sign_test(pos: int, neg: int) -> float | None:
    """Exact two-sided binomial sign test (ties dropped)."""
    from math import comb

    n = pos + neg
    if n == 0:
        return None
    k = min(pos, neg)
    return min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2 ** n)


def cw_analysis(rows: list[dict], requests: list[dict], monitor_start: datetime) -> dict:
    """Reporting delay (minutes ending after monitor start only) and the per-minute
    information gap: CloudWatch EstimatedTPMQuotaUsage vs client-measured
    consumption and nominal reservation (input + max_tokens). EXPLORATORY."""
    d = [x for x in cw_monitor.delays(rows) if x["label"] == "profile_Invocations"
         and datetime.fromisoformat(x["period_start"]) + timedelta(seconds=60) >= monitor_start]
    fs = [x["first_seen_s"] for x in d]
    minute: dict[str, dict] = defaultdict(lambda: {"consumed": 0, "reserved": 0, "requests": 0})
    for e in requests:
        if e.get("role") == "warmup":
            continue
        k = datetime.fromtimestamp(e["start_ts"], tz=timezone.utc).replace(second=0, microsecond=0).isoformat()
        minute[k]["requests"] += 1
        minute[k]["consumed"] += int(e.get("input_tokens") or 0) + int(e.get("output_tokens") or 0)
        if not e.get("throttled") and e.get("error_code") is None:
            minute[k]["reserved"] += int(e.get("nominal_reservation") or 0)
    cwm = {lab: cw_monitor_series(rows, lab) for lab in ("profile_EstimatedTPMQuotaUsage", "profile_InputTokenCount",
                                                         "profile_OutputTokenCount", "profile_Invocations")}
    joined = []
    for k, v in sorted(minute.items()):
        est = cwm["profile_EstimatedTPMQuotaUsage"].get(k)
        if est is None:
            continue
        joined.append({"minute": k, **v, "cw_estimated_tpm_usage": est,
                       "cw_tokens": (cwm["profile_InputTokenCount"].get(k) or 0) + (cwm["profile_OutputTokenCount"].get(k) or 0),
                       "cw_invocations": cwm["profile_Invocations"].get(k)})
    ratio = [j["cw_estimated_tpm_usage"] / j["consumed"] for j in joined if j["consumed"] > 10_000]
    return {"delay_first_seen_s": {"n": len(fs), "median": _q(fs, 0.5), "p90": _q(fs, 0.9), "max": max(fs) if fs else None,
                                   "resolution_s": 20.0, "revised_minutes": sum(x["revised"] for x in d)},
            "per_minute": joined,
            "estimated_usage_over_consumed": {"n": len(ratio), "median": _q(ratio, 0.5), "min": min(ratio) if ratio else None,
                                              "max": max(ratio) if ratio else None}}


def cw_monitor_series(rows: list[dict], label: str) -> dict[str, float]:
    latest: dict[str, tuple[str, float]] = {}
    for r in rows:
        if r["label"] == label and (r["period_start"] not in latest or r["fetched_at"] >= latest[r["period_start"]][0]):
            latest[r["period_start"]] = (r["fetched_at"], r["value"])
    return {datetime.fromisoformat(k).astimezone(timezone.utc).isoformat(): v for k, (_, v) in latest.items()}


# ---------------------------------------------------------------------------
# Figures (real AWS data; every title says so)
# ---------------------------------------------------------------------------
def fig_dispatch(s3: dict, s3b: dict, plt) -> Path:
    fig, ax = plt.subplots(figsize=(4.6, 3.0))
    for data, color, name in ((s3, ORANGE, "threaded, 1 process"), (s3b, BLUE, "multi-process, warmed")):
        n = sorted(int(k) for k in data)
        ax.plot(n, [data[str(k)]["dispatch_spread_s"] for k in n], color=color, lw=2, marker="o", ms=5, label=name)
    allx = sorted({int(k) for k in list(s3) + list(s3b)})
    lim = [0.25 * (s3b.get(str(k)) or s3[str(k)])["duration_p50_s"] for k in allx]
    ax.plot(allx, lim, color=INK2, lw=1, ls="--")
    ax.annotate("validity limit: 0.25 × request duration", (allx[-1], lim[-1]), textcoords="offset points", xytext=(0, -12),
                ha="right", color=INK2, fontsize=7.5)
    ax.set_yscale("log")
    ax.set_xlabel("requests in one burst")
    ax.set_ylabel("dispatch spread (s, log)")
    ax.set_title("Burst dispatch capability (real Bedrock, us-east-1)", fontsize=9, color=INK, loc="left")
    ax.legend(loc="lower right", fontsize=7.5)
    p = PLOTS / "w2_dispatch_capability.png"
    fig.savefig(p)
    plt.close(fig)
    return p


def fig_reservation_vs_throttle(ladder: dict, formal: dict, q_tpm: float, reached: dict, plt) -> Path:
    """Every E1-L trial: nominal conditioner reservation (x TPM) vs token-quota probe throttling."""
    fig, ax = plt.subplots(figsize=(4.6, 3.0))
    pts = {"M_lo": ([], []), "M_hi": ([], [])}
    trials = [t for r in ladder.values() for t in r["trials"]] + formal["trials"]
    for t in trials:
        if t.get("excluded"):
            continue
        pts[t["arm"]][0].append(reached.get(t["trial_id"], 0.0) / q_tpm)
        pts[t["arm"]][1].append(t["probe_throttle"])
    for arm, color, name in (("M_lo", ORANGE, "control (max_tokens 128)"), ("M_hi", BLUE, "conditioners max_tokens 10,000")):
        ax.scatter(pts[arm][0], pts[arm][1], s=28, color=color, edgecolor="white", linewidth=1.2, label=name, zorder=3)
    ax.axvline(1.0, color=INK2, lw=1, ls="--")
    ax.annotate("1 × TPM quota", (1.0, 0.5), textcoords="offset points", xytext=(4, 0), color=INK2, fontsize=7.5)
    ax.set_ylim(-0.05, 1.0)
    ax.set_xlim(left=0)
    ax.set_xlabel("tokens reserved at once that reached Bedrock (× TPM)")
    ax.set_ylabel("share of probes throttled")
    n_plot = len(pts["M_lo"][0]) + len(pts["M_hi"][0])
    ax.set_title(f"Reservation vs probe throttling, {n_plot} valid trials (real Bedrock)", fontsize=9, color=INK, loc="left")
    ax.legend(loc="upper left", fontsize=7.5)
    p = PLOTS / "w2_reservation_vs_throttle.png"
    fig.savefig(p)
    plt.close(fig)
    return p


def fig_formal_effects(effects: dict, mde: float, plt, note: str = "") -> Path | None:
    if not effects:
        return None
    order = ["during", "0.0", "1.0", "5.0", "15.0", "30.0", "60.0"]
    keys = [k for k in order if k in effects]
    fig, ax = plt.subplots(figsize=(4.6, 3.0))
    for i, k in enumerate(keys):
        c = effects[k]
        if c.get("mean") is None:
            continue
        lo, hi = c.get("ci95") or (c["mean"], c["mean"])
        ax.plot([i, i], [lo, hi], color=BLUE, lw=2, solid_capstyle="round")
        ax.scatter([i], [c["mean"]], s=36, color=BLUE, edgecolor="white", linewidth=1.2, zorder=3)
        ax.annotate(c["status"], (i, hi), textcoords="offset points", xytext=(0, 5), ha="center", fontsize=7, color=INK2)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.axhline(mde, color=INK2, lw=1, ls="--")
    ax.annotate(f"MDE {mde}", (len(keys) - 1, mde), textcoords="offset points", xytext=(0, 4), ha="right", fontsize=7.5, color=INK2)
    ax.set_xticks(range(len(keys)), ["during" if k == "during" else f"+{float(k):g} s" for k in keys])
    ax.set_ylim(-0.25, max(0.5, mde + 0.1))
    if note:
        ax.annotate(note, (0.0, 0.42), xycoords=("axes fraction", "data"), fontsize=7.5, color=INK2)
    ax.set_xlabel("probe release (relative to conditioner completion)")
    ax.set_ylabel("probe throttle, M_hi − M_lo (95% CI)")
    ax.set_title("E1-L formal at 2× TPM: paired effect by delay (real Bedrock)", fontsize=9, color=INK, loc="left")
    p = PLOTS / "w2_formal_effects.png"
    fig.savefig(p)
    plt.close(fig)
    return p


def _formal_note(trials: list[dict]) -> str:
    v = [t for t in trials if not t.get("excluded")]
    hi = [t for t in v if t["arm"] == "M_hi"]
    thr = sum(round((t["probe_throttle"] or 0) * 100) for t in hi)
    return (f"{thr} of {100 * len(hi):,} probes throttled in {len(hi)} valid M_hi trials;\n"
            "every paired difference was 0, so the 95% CIs have zero width")


def fig_503(trials_503: dict, plt) -> Path | None:
    """EXPLORATORY: conditioner 503 share per trial by arm."""
    if not trials_503:
        return None
    fig, ax = plt.subplots(figsize=(4.6, 3.0))
    for i, (arm, color, name) in enumerate((("M_lo", ORANGE, "control (128)"), ("M_hi", BLUE, "max_tokens 10,000"))):
        ys = [v["share_503"] for v in trials_503.values() if v["arm"] == arm]
        xs = [i + (j % 13 - 6) * 0.03 for j in range(len(ys))]
        ax.scatter(xs, ys, s=22, color=color, edgecolor="white", linewidth=1.0, zorder=3)
        if ys:
            ax.annotate(f"{sum(y > 0 for y in ys)} of {len(ys)} trials with any 503", (i, max(ys)), textcoords="offset points",
                        xytext=(0, 8), ha="center", fontsize=7.5, color=INK)
    ax.set_xticks([0, 1], ["control\nmax_tokens 128", "M_hi\nmax_tokens 10,000"])
    ax.set_ylim(top=ax.get_ylim()[1] * 1.15)
    ax.set_xlim(-0.6, 1.6)
    ax.set_ylabel("share of conditioners with HTTP 503")
    ax.set_title("EXPLORATORY: 'Service capacity limit' 503s per trial (real Bedrock)", fontsize=9, color=INK, loc="left")
    p = PLOTS / "w2_exploratory_503.png"
    fig.savefig(p)
    plt.close(fig)
    return p


def fig_cw_gap(per_minute: list[dict], plt) -> Path | None:
    """EXPLORATORY: per minute, nominal reservation vs consumption vs CloudWatch EstimatedTPMQuotaUsage."""
    if not per_minute:
        return None
    fig, ax = plt.subplots(figsize=(6.0, 3.0))
    x = [datetime.fromisoformat(j["minute"]) - timedelta(hours=5) for j in per_minute]  # EST
    ax.scatter(x, [j["reserved"] / 1e6 for j in per_minute], s=26, color=BLUE, edgecolor="white", linewidth=1.0, zorder=3,
               label="reserved (input + max_tokens), client-side")
    ax.scatter(x, [j["cw_estimated_tpm_usage"] / 1e6 for j in per_minute], s=26, color=ORANGE, edgecolor="white", linewidth=1.0,
               zorder=4, label="CloudWatch EstimatedTPMQuotaUsage")
    ax.axhline(8.0, color=INK2, lw=1, ls="--")
    ax.annotate("8M TPM quota", (x[0], 8.0), textcoords="offset points", xytext=(2, 4), fontsize=7.5, color=INK2)
    ax.set_ylabel("tokens per minute (M)")
    ax.set_xlabel("minute (New York time)")
    ax.set_title("EXPLORATORY: CloudWatch vs tokens reserved, active minutes only (real Bedrock)", fontsize=9, color=INK, loc="left")
    ax.legend(loc="upper left", fontsize=7.5)
    import matplotlib.dates as mdates

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    p = PLOTS / "w2_cloudwatch_gap.png"
    fig.savefig(p)
    plt.close(fig)
    return p


def run() -> dict:
    data = load()
    cfg = config()
    plt = _plt()
    PLOTS.mkdir(parents=True, exist_ok=True)
    q = cfg["verified_quotas"]["tpm"]
    ladder_reqs = [e for r in data["ladder"].values() for e in r["requests"]]
    formal = data["formal"]
    effects = e1l.cell_effects(formal["trials"])
    design = data["ledger"]["experiments"].get("E1L_formal_mp", {}).get("design")
    from slc.reservation.probe import ProbeDesign

    pd = ProbeDesign(**{k: design[k] for k in ("q_tpm", "q_rpm", "input_tokens", "n_conditioner", "n_probe", "m_hi", "m_lo",
                                               "probe_max_tokens", "output_tokens")}) if design else None
    verdict = e1l.verdict(effects, e1l.regime_ok(formal["trials"], pd)) if pd and effects else None
    t503 = per_trial_503(ladder_reqs + formal["requests"])
    reached = reached_reservation(ladder_reqs + formal["requests"])
    hi_ok = {t["trial_id"] for t in formal["trials"] if t["arm"] == "M_lo" or reached.get(t["trial_id"], 0) >= 1.1 * q}
    sens_trials = [t for t in formal["trials"] if t["trial_id"] in hi_ok]
    sensitivity = {"rule": "M_hi trials kept only if reservation that reached Bedrock >= 1.1 x TPM (post hoc)",
                   "n_hi_dropped": sum(1 for t in formal["trials"] if t["trial_id"] not in hi_ok),
                   "effects": e1l.cell_effects(sens_trials)}
    sensitivity["verdict"] = e1l.verdict(sensitivity["effects"], e1l.regime_ok(sens_trials, pd)) if pd else None
    reached_hi = [reached.get(t["trial_id"], 0) / q for t in formal["trials"] if t["arm"] == "M_hi"]
    all_reqs = []
    for p in ROOT.glob("**/requests.jsonl"):
        all_reqs += _jsonl(p)
    cw = cw_analysis(data["cw"], all_reqs, datetime(2026, 12, 5, 12, 34, tzinfo=timezone.utc))
    figs = [fig_dispatch(data["s3"], data["s3b"], plt), fig_reservation_vs_throttle(data["ladder"], formal, q, reached, plt),
            fig_formal_effects(effects, e1l.MDE, plt, note=_formal_note(formal["trials"])), fig_503(t503, plt), fig_cw_gap(cw["per_minute"], plt)]
    out = {"generated_utc": datetime.now(timezone.utc).isoformat(), "ledger_totals": data["ledger"]["totals"],
           "ladder": json.loads((ROOT / "E1L_ladder_mp" / "analysis.json").read_text()) if (ROOT / "E1L_ladder_mp" / "analysis.json").exists() else None,
           "formal": {"n_trials": len(formal["trials"]), "n_excluded": sum(bool(t.get("excluded")) for t in formal["trials"]),
                      "exclusion_flags": [t["validity_flags"] for t in formal["trials"] if t.get("excluded")],
                      "effects": effects, "verdict": verdict, "sensitivity_reached_reservation": sensitivity,
                      "m_hi_reached_reservation_x_tpm": {"min": min(reached_hi) if reached_hi else None,
                                                         "median": _q(reached_hi, 0.5), "max": max(reached_hi) if reached_hi else None}},
           "exploratory": {"conditioners_by_arm": exploratory_by_arm(ladder_reqs + formal["requests"]),
                           "paired_503": paired_503(t503), "per_trial_503": t503},
           "cloudwatch": {k: v for k, v in cw.items() if k != "per_minute"}, "cloudwatch_per_minute": cw["per_minute"],
           "figures": [str(f) for f in figs if f]}
    SUMMARY.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY.write_text(json.dumps(out, indent=2, default=str))
    return out


if __name__ == "__main__":  # pragma: no cover
    o = run()
    print(json.dumps({k: o[k] for k in ("ledger_totals", "figures")}, indent=2, default=str))
    print(json.dumps(o["formal"]["verdict"], default=str)[:600])
    print(json.dumps(o["exploratory"]["paired_503"], default=str))
    print(json.dumps(o["cloudwatch"], default=str)[:800])
