"""P0 audit of the window-2 HTTP 503 "Service capacity limit" errors (EXPLORATORY data).

    python -m slc.capacity.audit        -> experiments/summaries/capacity/p0_503_audit.json

Read-only on the raw data. Questions answered:
  1. census: where every ServiceUnavailableException in the window-2 raw files sits
  2. provenance: what the raw record shows for each 503 (HTTP status, message, timing)
  3. client-error separation: transport errors (no server response) are never counted as 503
  4. denominators: the reported 0.57 pp under alternative, defensible denominators
  5. concentration and associations: by trial, delay, rep, run order, dispatch spread,
     warm-up / connection errors, worker process, and position inside the burst
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from slc.capacity import stats
from slc.capacity.evidence import WINDOW2_ROOT
from slc.paths import SUMMARIES_DIR

OUT = SUMMARIES_DIR / "capacity" / "p0_503_audit.json"
CAP_503 = "ServiceUnavailableException"
CAP_MSG = "Service capacity limit has been reached"
# no HTTP response from Bedrock: the request may never have reached the provider
CLIENT_ERRORS = ("EndpointConnectionError", "SSLError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError")
NY = ZoneInfo("America/New_York")
N_PROCS = 8  # overnight_mp._dispatch: min(8, ceil(1621/125)) for every ladder/formal trial


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.open(encoding="utf-8")] if p.exists() else []


def load(root: Path = WINDOW2_ROOT) -> dict:
    trials, reqs, warm = [], [], []
    for exp, sub in (("ladder", "E1L_ladder_mp/x1.2"), ("ladder", "E1L_ladder_mp/x2.0"), ("formal", "E1L_formal_mp")):
        d = root / sub
        for t in _jsonl(d / "trials.jsonl"):
            trials.append({**t, "experiment": exp})
        reqs += _jsonl(d / "requests.jsonl")
        warm += _jsonl(d / "warmup.jsonl")
    return {"trials": trials, "requests": reqs, "warmup": warm}


def census(root: Path = WINDOW2_ROOT) -> dict:
    """Every ServiceUnavailableException in every raw request/warm-up file."""
    out = {}
    for p in sorted(root.rglob("*.jsonl")):
        if p.name not in {"requests.jsonl", "warmup.jsonl"}:
            continue
        c = Counter()
        n = 0
        for line in p.open(encoding="utf-8"):
            e = json.loads(line)
            n += 1
            if e.get("error_code") == CAP_503:
                c[(e.get("role"), e.get("arm"), e.get("max_tokens"))] += 1
        out[str(p.relative_to(root))] = {"records": n, "n_503": sum(c.values()),
                                         "by_role_arm_max_tokens": {"|".join(map(str, k)): v for k, v in sorted(c.items(), key=str)}}
    return out


def provenance(reqs: list[dict]) -> dict:
    e503 = [e for e in reqs if e.get("error_code") == CAP_503]
    e2e = [e["e2e_ms"] for e in e503 if e.get("e2e_ms") is not None]
    ok_cond = [e["e2e_ms"] for e in reqs if e.get("role") == "conditioner" and e.get("success")]
    return {
        "n": len(e503),
        "http_status": dict(Counter(str(e.get("http_status")) for e in e503)),
        "messages": dict(Counter(e.get("error_message") for e in e503)),
        "throttle_cause": dict(Counter(str(e.get("throttle_cause")) for e in e503)),
        "flagged_throttled": sum(bool(e.get("throttled")) for e in e503),
        "had_first_token": sum(e.get("first_token_ts") is not None for e in e503),
        "had_usage_tokens": sum(e.get("output_tokens") is not None for e in e503),
        "aws_request_id_recorded": sum(e.get("aws_request_id") is not None for e in e503),
        "retry_count": dict(Counter(str(e.get("retry_count")) for e in e503)),
        "e2e_ms_q": {q: float(np.quantile(e2e, q)) for q in (0.0, 0.1, 0.5, 0.9, 1.0)} if e2e else None,
        "success_conditioner_e2e_ms_q": {q: float(np.quantile(ok_cond, q)) for q in (0.1, 0.5, 0.9)} if ok_cond else None,
        "interpretation": ("HTTP status 503 comes from the botocore error ResponseMetadata of the ConverseStream call, so "
                           "each was returned by the service before any stream event (no first token, no usage). The "
                           "client did not record the x-amzn-RequestId for errors (aws_request_id is only read on "
                           "success), so individual 503s cannot be matched to AWS-side records."),
    }


def client_error_separation(reqs: list[dict]) -> dict:
    codes = Counter(e.get("error_code") for e in reqs if e.get("error_code"))
    client = [e for e in reqs if e.get("error_code") in CLIENT_ERRORS]
    return {
        "error_codes": dict(codes),
        "client_errors_with_http_status": sum(e.get("http_status") is not None for e in client),
        "503_records_that_are_client_errors": sum(e.get("error_code") == CAP_503 and e.get("http_status") != 503 for e in reqs),
        "client_errors_by_arm_role": dict(Counter(f"{e['arm']}|{e['role']}" for e in client)),
        "counted_as_503": 0,  # the 503 metric matches error_code == ServiceUnavailableException only
    }


def trial_table(data: dict) -> list[dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for e in data["requests"]:
        by[e["trial_id"]].append(e)
    wby: dict[str, list[dict]] = defaultdict(list)
    for w in data["warmup"]:
        wby[w["trial_id"]].append(w)
    rows = []
    for i, t in enumerate(data["trials"]):
        xs = by[t["trial_id"]]
        cond = [e for e in xs if e["role"] == "conditioner"]
        probe = [e for e in xs if e["role"] == "probe"]
        reached = [e for e in cond if e.get("error_code") not in CLIENT_ERRORS]
        c503 = [e for e in cond if e.get("error_code") == CAP_503]
        rows.append({
            "trial_id": t["trial_id"], "experiment": t["experiment"], "run_order": i, "arm": t["arm"],
            "delay": str(t["delay"]), "rep": t["rep"], "pair": t["trial_id"].rsplit("-", 1)[0],
            "excluded": bool(t.get("excluded")), "completed_ny": datetime.fromisoformat(t["completed_utc"]).astimezone(NY).strftime("%H:%M"),
            "n_cond": len(cond), "n_probe": len(probe), "n_cond_reached": len(reached),
            "n_503_cond": len(c503), "n_503_probe": sum(e.get("error_code") == CAP_503 for e in probe),
            "n_client_err_cond": len(cond) - len(reached),
            "n_client_err_warm": sum(w.get("error_code") in CLIENT_ERRORS for w in wby[t["trial_id"]]),
            "dispatch_spread_s": t.get("dispatch_spread_s"),
            "n_throttled": sum(bool(e.get("throttled")) for e in xs),
            "worker_503": dict(Counter(e["seq"] % N_PROCS for e in c503)),
            "t503_q": [float(np.quantile([e["t"] for e in c503], q)) for q in (0, 0.5, 1)] if c503 else None,
        })
    return rows


def _pairs(rows: list[dict], *, num: str, den: str, keep) -> list[tuple[int, int, int, int]]:
    p: dict[str, dict] = defaultdict(dict)
    for r in rows:
        if keep(r):
            p[r["pair"]][r["arm"]] = r
    return [(v["M_hi"][num], v["M_hi"][den], v["M_lo"][num], v["M_lo"][den])
            for v in p.values() if "M_hi" in v and "M_lo" in v and v["M_hi"][den] and v["M_lo"][den]]


def denominators(rows: list[dict]) -> dict:
    """The exploratory paired effect under alternative definitions. None is confirmatory."""
    for r in rows:
        r["n_503_all"] = r["n_503_cond"] + r["n_503_probe"]
        r["n_offered"] = r["n_cond"] + r["n_probe"]
    excl_pairs = {r["pair"] for r in rows if r["excluded"]}
    variants = {
        "V0_reported: conditioners, ladder+formal, all pairs": dict(num="n_503_cond", den="n_cond", keep=lambda r: True),
        "V1: all offered inference requests (conditioners+probes)": dict(num="n_503_all", den="n_offered", keep=lambda r: True),
        "V2: conditioners that reached Bedrock (client errors removed)": dict(num="n_503_cond", den="n_cond_reached",
                                                                               keep=lambda r: True),
        "V3: formal only, excluded pair removed": dict(num="n_503_cond", den="n_cond",
                                                        keep=lambda r: r["experiment"] == "formal" and r["pair"] not in excl_pairs),
        "V4: formal only, excluded pair removed, reached denominator": dict(
            num="n_503_cond", den="n_cond_reached", keep=lambda r: r["experiment"] == "formal" and r["pair"] not in excl_pairs),
    }
    out = {}
    for name, v in variants.items():
        cl = _pairs(rows, **v)
        diffs = [a / b - c / d for a, b, c, d in cl]
        pos, neg = sum(x > 0 for x in diffs), sum(x < 0 for x in diffs)
        out[name] = {**stats.mean_ci(diffs), "n_pairs_hi_gt_lo": pos, "n_pairs_lo_gt_hi": neg, "ties": len(diffs) - pos - neg,
                     "sign_test_p": stats.sign_test(pos, neg), "sign_flip_p": stats.sign_flip_test(diffs, seed=1),
                     "pooled": stats.cluster_bootstrap(cl, seed=1)}
    return out


def concentration(rows: list[dict]) -> dict:
    hi = [r for r in rows if r["arm"] == "M_hi"]
    counts = sorted((r["n_503_cond"] for r in hi), reverse=True)
    tot = sum(counts)
    keys = ("dispatch_spread_s", "n_client_err_cond", "n_client_err_warm", "run_order", "rep")
    assoc = {k: stats.spearman([r[k] for r in hi], [r["n_503_cond"] for r in hi]) for k in keys}
    by_delay = defaultdict(lambda: [0, 0, 0])
    for r in hi:
        b = by_delay[r["delay"]]
        b[0] += r["n_503_cond"]
        b[1] += r["n_cond"]
        b[2] += r["n_503_cond"] > 0
    worker = Counter()
    for r in hi:
        worker.update({int(k): v for k, v in r["worker_503"].items()})
    w = np.array([worker.get(k, 0) for k in range(N_PROCS)], float)
    chi2 = float(((w - w.mean()) ** 2 / w.mean()).sum()) if w.sum() else None
    per_trial_max_worker_share = [max(r["worker_503"].values()) / r["n_503_cond"] for r in hi if r["n_503_cond"] >= 5]
    return {
        "m_hi_trials": len(hi), "m_hi_trials_with_any_503": sum(c > 0 for c in counts),
        "m_lo_trials_with_any_503": sum(r["n_503_cond"] > 0 for r in rows if r["arm"] == "M_lo"),
        "top_counts": counts[:10], "share_in_top3_trials": sum(counts[:3]) / tot if tot else None,
        "dispersion_index_m_hi": stats.dispersion_index([r["n_503_cond"] for r in hi], [r["n_cond"] for r in hi]),
        "spearman_with_trial_503_count_m_hi": assoc,
        "by_delay_m_hi": {k: {"n_503": v[0], "n_cond": v[1], "trials_with_503": v[2]} for k, v in sorted(by_delay.items())},
        "by_worker_process_m_hi": {str(k): int(w[k]) for k in range(N_PROCS)}, "worker_chi2_df7": chi2,
        "per_trial_max_worker_share_q50": float(np.median(per_trial_max_worker_share)) if per_trial_max_worker_share else None,
        "trials_with_503": [{k: r[k] for k in ("trial_id", "completed_ny", "n_503_cond", "n_503_probe", "n_cond_reached",
                                               "n_client_err_cond", "n_client_err_warm", "dispatch_spread_s", "t503_q", "excluded")}
                            for r in sorted(rows, key=lambda r: -r["n_503_cond"]) if r["n_503_cond"] or r["n_503_probe"]],
    }


def within_burst_timing(reqs: list[dict]) -> dict:
    """Start offset t (s after fire) of 503 vs non-503 conditioners in M_hi trials that had any 503."""
    hit = {e["trial_id"] for e in reqs if e.get("error_code") == CAP_503}
    a = [e["t"] for e in reqs if e["trial_id"] in hit and e["role"] == "conditioner" and e.get("error_code") == CAP_503]
    b = [e["t"] for e in reqs if e["trial_id"] in hit and e["role"] == "conditioner" and e.get("error_code") != CAP_503]
    q = lambda xs: {str(p): float(np.quantile(xs, p)) for p in (0.1, 0.5, 0.9)} if xs else None  # noqa: E731
    return {"t_503": q(a), "t_other_same_trials": q(b), "n_503": len(a), "n_other": len(b)}


def worker_clustering(reqs: list[dict], *, n_mc: int = 20_000, seed: int = 3) -> dict:
    """Within each M_hi trial with >= 5 503s: are 503s spread over the 8 worker processes (each with
    its own boto3 client and connection pool) as a uniform draw from that trial's conditioners would be?
    Monte Carlo test on the chi-square statistic, conditioning on the per-process conditioner counts."""
    rng = np.random.default_rng(seed)
    by: dict[str, list[dict]] = defaultdict(list)
    for e in reqs:
        if e["role"] == "conditioner" and e["arm"] == "M_hi":
            by[e["trial_id"]].append(e)
    out = {}
    for tid, xs in sorted(by.items()):
        k = sum(e.get("error_code") == CAP_503 for e in xs)
        if k < 5:
            continue
        proc = np.array([e["seq"] % N_PROCS for e in xs])
        hit = np.array([e.get("error_code") == CAP_503 for e in xs])
        n_p = np.bincount(proc, minlength=N_PROCS)
        exp = k * n_p / n_p.sum()
        obs = np.bincount(proc[hit], minlength=N_PROCS)
        chi = float(((obs - exp) ** 2 / exp).sum())
        sims = np.array([np.bincount(proc[rng.choice(len(xs), k, replace=False)], minlength=N_PROCS) for _ in range(n_mc)])
        chis = ((sims - exp) ** 2 / exp).sum(1)
        out[tid] = {"n_503": int(k), "by_process": obs.tolist(), "chi2": chi, "p_mc": float((1 + (chis >= chi - 1e-9).sum()) / (1 + n_mc))}
    return out


def probe_exposure(reqs: list[dict]) -> dict:
    """128-token probes sent from the same processes while M_hi conditioners received 503s ("during" trials).
    Probes and conditioners overlap in time only in "during" trials."""
    hit = {e["trial_id"] for e in reqs if e.get("error_code") == CAP_503}
    rows = []
    for tid in sorted(hit):
        if "-during-" not in tid:
            continue
        cond = [e for e in reqs if e["trial_id"] == tid and e["role"] == "conditioner"]
        probes = [e for e in reqs if e["trial_id"] == tid and e["role"] == "probe"]
        last_503_end = max(e["end_ts"] for e in cond if e.get("error_code") == CAP_503)
        overl = [p for p in probes if p["start_ts"] <= last_503_end]
        rows.append({"trial_id": tid, "cond_503_share": sum(e.get("error_code") == CAP_503 for e in cond) / len(cond),
                     "probes": len(probes), "probes_started_before_last_503_returned": len(overl),
                     "probe_503": sum(p.get("error_code") == CAP_503 for p in probes)})
    return {"label": "EXPLORATORY; probes are not an independent client", "trials": rows}


def other_provider_errors(reqs: list[dict]) -> dict:
    xs = [e for e in reqs if e.get("error_code") and e["error_code"] not in CLIENT_ERRORS and e["error_code"] != CAP_503]
    return {"n": len(xs), "rows": [{k: e.get(k) for k in ("trial_id", "role", "max_tokens", "error_code", "http_status",
                                                          "error_message", "e2e_ms")} for e in xs]}


def planning_inputs(rows: list[dict]) -> dict:
    """Between-trial variability used for E1-R sample-size planning (formal, valid trials)."""
    f = [r for r in rows if r["experiment"] == "formal" and not r["excluded"]]
    hi = [r["n_503_cond"] / r["n_cond"] for r in f if r["arm"] == "M_hi"]
    lo = [r["n_503_cond"] / r["n_cond"] for r in f if r["arm"] == "M_lo"]
    pos = [x for x in hi if x > 0]
    return {"n_hi": len(hi), "n_lo": len(lo), "p_any_hi": len(pos) / len(hi) if hi else None,
            "p_any_lo": sum(x > 0 for x in lo) / len(lo) if lo else None, "positive_shares_hi": pos,
            "mean_hi": float(np.mean(hi)) if hi else None, "sd_hi": float(np.std(hi, ddof=1)) if len(hi) > 1 else None,
            "mean_lo": float(np.mean(lo)) if lo else None}


def run(root: Path = WINDOW2_ROOT, out: Path = OUT) -> dict:
    data = load(root)
    rows = trial_table(data)
    res = {"generated_utc": datetime.now(timezone.utc).isoformat(), "label": "EXPLORATORY (window 2, not pre-registered)",
           "census": census(root), "provenance": provenance(data["requests"]),
           "client_error_separation": client_error_separation(data["requests"]),
           "denominators": denominators(rows), "concentration": concentration(rows),
           "within_burst_timing": within_burst_timing(data["requests"]), "planning_inputs": planning_inputs(rows),
           "worker_clustering": worker_clustering(data["requests"]), "probe_exposure": probe_exposure(data["requests"]),
           "other_provider_errors": other_provider_errors(data["requests"]),
           "trials": rows}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, default=str) + "\n", encoding="utf-8")
    return res


if __name__ == "__main__":  # pragma: no cover
    r = run()
    print(json.dumps({k: r[k] for k in ("provenance", "client_error_separation", "concentration", "within_burst_timing")},
                     indent=1, default=str)[:12000])
    for k, v in r["denominators"].items():
        print(k, {x: v[x] for x in ("n", "mean", "ci95", "n_pairs_hi_gt_lo", "n_pairs_lo_gt_hi", "sign_test_p", "sign_flip_p")})
        print("   pooled", {x: v["pooled"].get(x) for x in ("events_t", "n_t", "events_c", "n_c", "risk_difference", "rd_ci95_boot")})
