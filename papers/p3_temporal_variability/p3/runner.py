"""Gated, resumable P3.0 runner.

    python -m p3.runner preflight          # free/near-free reads: identity, quotas, CloudWatch usage, clock, host
    python -m p3.runner calibrate          # BILLABLE (176 requests): output-length + fixed-rate check, then freeze
    python -m p3.runner campaign           # BILLABLE: 48 windows at UTC hh:00/hh:30; resumable; never repeats a window
    python -m p3.runner status

Nothing billable runs unless configs/p3_0_24h.yaml has approval.approved: true, approved_by,
approved_utc and the command in approval.scope. The approval and the worst-case budget are re-checked
before every window. The campaign refuses to start unless calibration.json is frozen and the
workload/window config still hashes to the calibrated value.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from p3 import paths
from p3.budget import Ledger
from p3.workload import load_config, window_schedule, window_starts

CONFIG = "p3_0_24h.yaml"


class Blocked(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Gate (pure; tested)
# ---------------------------------------------------------------------------
def approval_problems(cfg: dict, scope: str) -> list[str]:
    a = cfg.get("approval") or {}
    p = []
    if a.get("approved") is not True:
        p.append("approval.approved is not true")
    for k in ("approved_by", "approved_utc"):
        if not a.get(k):
            p.append(f"approval.{k} is empty")
    if scope not in (a.get("scope") or []):
        p.append(f"{scope} not in approval.scope")
    return p


def require(cfg: dict, scope: str) -> None:
    p = approval_problems(cfg, scope)
    if p:
        raise Blocked("billable run refused: " + "; ".join(p) + f" (configs/{CONFIG})")


def frozen_hash(cfg: dict) -> str:
    keep = {k: cfg[k] for k in ("model_id", "source_region", "workload", "window", "slo")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


def window_plan(first_start: float, cfg: dict, done: dict[int, str], now: float) -> list[tuple[int, float, str]]:
    """[(index, start, action)] for windows not yet recorded. action: run | missed (start already passed)."""
    tol = cfg["window"]["late_start_tolerance_s"]
    out = []
    for i, s in enumerate(window_starts(first_start, cfg)):
        if i in done:
            continue
        out.append((i, s, "missed" if now > s + tol else "run"))
    return out


def worst_case_window(cfg: dict, input_tokens: float) -> dict:
    n = len(window_schedule(cfg))
    pr = cfg["pricing_usd_per_million"]
    mt = cfg["workload"]["max_tokens"]
    return {"requests": n, "tokens": n * (input_tokens + mt),
            "usd": n * (input_tokens / 1e6 * pr["input"] + mt / 1e6 * pr["output"])}


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def run_dir(cfg: dict) -> Path:
    return paths.RUNS_DIR / cfg["campaign"]


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.open()] if p.exists() else []


def _append(p: Path, row: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")
        fh.flush()


def _day(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# AWS reads
# ---------------------------------------------------------------------------
def _session(cfg: dict):  # pragma: no cover - AWS
    import boto3

    return boto3.Session(profile_name=cfg.get("identity") or None, region_name=cfg["source_region"])


CW_METRICS = ("Invocations", "InvocationThrottles", "InvocationServerErrors", "InvocationClientErrors",
              "InputTokenCount", "OutputTokenCount", "EstimatedTPMQuotaUsage", "InvocationLatency",
              "TimeToFirstToken", "OutputTokensPerSecond")


def cw_queries(cfg: dict, period: int = 60) -> list[dict]:
    q = []
    for dn, dims in (("profile", [{"Name": "ModelId", "Value": cfg["model_id"]}]), ("account", [])):
        for m in CW_METRICS:
            stat = "Average" if m in ("InvocationLatency", "TimeToFirstToken", "OutputTokensPerSecond") else "Sum"
            q.append({"Id": f"{dn}_{m}".lower(), "Label": f"{dn}_{m}",
                      "MetricStat": {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": m, "Dimensions": dims},
                                     "Period": period, "Stat": stat}})
    return q


def account_tokens_24h(cfg: dict, s=None) -> float:  # pragma: no cover - AWS
    s = s or _session(cfg)
    cw = s.client("cloudwatch")
    now = datetime.now(timezone.utc)
    qs = [q for q in cw_queries(cfg, 300) if q["Label"] in ("account_InputTokenCount", "account_OutputTokenCount")]
    r = cw.get_metric_data(MetricDataQueries=qs, StartTime=datetime.fromtimestamp(now.timestamp() - 86400, timezone.utc), EndTime=now)
    return float(sum(sum(x["Values"]) for x in r["MetricDataResults"]))


def cw_fetch(cfg: dict, start: float, end: float, s=None) -> list[dict]:  # pragma: no cover - AWS
    s = s or _session(cfg)
    cw = s.client("cloudwatch")
    r = cw.get_metric_data(MetricDataQueries=cw_queries(cfg), StartTime=datetime.fromtimestamp(start, timezone.utc),
                           EndTime=datetime.fromtimestamp(end, timezone.utc), ScanBy="TimestampAscending")
    return [{"label": x["Label"], "ts": t.isoformat(), "value": v} for x in r["MetricDataResults"]
            for t, v in zip(x["Timestamps"], x["Values"])]


def preflight(cfg: dict) -> dict:  # pragma: no cover - AWS
    s = _session(cfg)
    ident = s.client("sts").get_caller_identity()
    sq = s.client("service-quotas")
    codes = {"tpm": "L-DC7FF66C", "rpm": "L-3F110E0F", "model_tokens_per_day": "L-D2912E70",
             "cross_model_tokens_per_day": "L-E3F10727"}
    applied = {k: sq.get_service_quota(ServiceCode="bedrock", QuotaCode=c)["Quota"]["Value"] for k, c in codes.items()}
    used24 = account_tokens_24h(cfg, s)
    cw = s.client("cloudwatch")
    now = datetime.now(timezone.utc)
    # other Bedrock traffic in the account during the last hour (must be quiet during the campaign)
    ms = cw.list_metrics(Namespace="AWS/Bedrock", MetricName="Invocations", RecentlyActive="PT3H")["Metrics"]
    others = sorted({d["Value"] for m in ms for d in m["Dimensions"] if d["Name"] == "ModelId"} - {cfg["model_id"]})
    clock = subprocess.run(["chronyc", "tracking"], capture_output=True, text=True).stdout if Path("/usr/bin/chronyc").exists() else ""
    worst_remaining = 0.0
    led = Ledger(run_dir(cfg) / "ledger.json", cfg)
    cal = run_dir(cfg) / "calibration.json"
    inp = json.loads(cal.read_text())["input_tokens_mean"] if cal.exists() else 1100.0
    worst_remaining = worst_case_window(cfg, inp)["tokens"] * cfg["window"]["count"]
    checks = {
        "account": ident["Account"] == cfg["account"],
        "role": f":assumed-role/{cfg['expected_role']}/" in ident["Arn"],
        "region": s.region_name == cfg["source_region"],
        "quotas_match": all(applied[k] == cfg["applied_quotas"][k] for k in codes),
        "cross_model_headroom": used24 + min(worst_remaining, cfg["caps"]["tokens_per_utc_day"])
                                <= cfg["applied_quotas"]["cross_model_tokens_per_day"] - cfg["safety"]["cross_model_headroom_tokens"],
        "no_other_bedrock_traffic_3h": not others,
        "clock_synced": ("Leap status     : Normal" in clock) if clock else False,
    }
    out = {"utc": now.isoformat(), "arn": ident["Arn"], "applied_quotas": applied, "account_tokens_last_24h": used24,
           "other_models_active_3h": others, "clock": clock[:500], "ledger": led.s, "checks": checks, "ok": all(checks.values())}
    p = run_dir(cfg) / f"preflight-{_day()}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, default=str))
    return out


# ---------------------------------------------------------------------------
# Window execution
# ---------------------------------------------------------------------------
def launch_window(cfg: dict, index: int, start: float, prefix: Path) -> dict:  # pragma: no cover - AWS
    spec = {"cfg": cfg, "window": index, "start_ts": start}
    sp = Path(f"{prefix}.spec.json")
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(spec, indent=1))
    p = subprocess.run([sys.executable, "-m", "p3.window", "--spec", str(sp), "--out", str(prefix)], cwd=paths.STUDY_DIR)
    if p.returncode != 0 or not Path(f"{prefix}.meta.json").exists():
        return {"crashed": True, "returncode": p.returncode}
    return json.loads(Path(f"{prefix}.meta.json").read_text())


def _wait(ts: float) -> None:  # pragma: no cover
    while time.time() < ts:
        time.sleep(min(5.0, ts - time.time()))


def calibrate(cfg: dict) -> dict:  # pragma: no cover - AWS
    from p3.analysis import calibration_summary

    require(cfg, "calibrate")
    c = copy.deepcopy(cfg)
    c["window"]["baseline"] = {"rate_rps": 0.2, "duration_s": 160, "arrivals": "steady"}   # 32 = each prompt twice
    c["window"]["fixed"] = {"rate_rps": cfg["window"]["fixed"]["rate_rps"], "duration_s": 180, "arrivals": "steady"}
    d = run_dir(cfg) / "calibration"
    start = (int(time.time() + 90) // 60 + 1) * 60.0
    meta = launch_window(c, -1, start, d / "cal")
    ev = _jsonl(d / "cal.requests.jsonl")
    led = Ledger(run_dir(cfg) / "ledger.json", cfg)
    led.record(ev, day=_day())
    res = calibration_summary(ev, meta, cfg)
    res["frozen_hash"] = frozen_hash(cfg)
    res["written_utc"] = datetime.now(timezone.utc).isoformat()
    (run_dir(cfg) / "calibration.json").write_text(json.dumps(res, indent=1, default=str))
    return res


def campaign(cfg: dict) -> dict:  # pragma: no cover - AWS
    from p3.analysis import window_summary

    require(cfg, "campaign")
    d = run_dir(cfg)
    cal_p = d / "calibration.json"
    if not cal_p.exists():
        raise Blocked("no calibration.json: run `python -m p3.runner calibrate` first")
    cal = json.loads(cal_p.read_text())
    if not cal.get("frozen"):
        raise Blocked(f"calibration not frozen: {cal.get('problems')}")
    if cal["frozen_hash"] != frozen_hash(cfg):
        raise Blocked("workload/window config changed after calibration")
    camp_p = d / "campaign.json"
    if camp_p.exists():
        camp = json.loads(camp_p.read_text())
    else:
        from p3.workload import first_start_after

        camp = {"first_start_ts": first_start_after(time.time(), cfg), "created_utc": datetime.now(timezone.utc).isoformat(),
                "frozen_hash": cal["frozen_hash"]}
        camp_p.write_text(json.dumps(camp, indent=1))
    led = Ledger(d / "ledger.json", cfg)
    if not led.s.get("ec2_started_utc"):
        led.s["ec2_started_utc"] = cfg.get("_ec2_started_utc") or datetime.now(timezone.utc).isoformat()
        led.save()
    aborted_run = 0
    s = _session(cfg)
    while True:
        done = {r["window"]: r["status"] for r in _jsonl(d / "windows.jsonl")}
        plan = window_plan(camp["first_start_ts"], cfg, done, time.time())
        if not plan:
            break
        i, S, action = plan[0]
        if action == "missed":
            _append(d / "windows.jsonl", {"window": i, "start_ts": S, "status": "missed",
                                           "recorded_utc": datetime.now(timezone.utc).isoformat()})
            continue
        _wait(S - cfg["window"]["warmup_lead_s"] - 20)
        cfg_now = load_config(CONFIG)
        require(cfg_now, "campaign")                                   # approval can be withdrawn at any time
        wc = worst_case_window(cfg, cal["input_tokens_mean"])
        try:
            acc = account_tokens_24h(cfg, s)
        except Exception as exc:  # noqa: BLE001
            acc = None
            led.note(kind="cloudwatch_error", error=str(exc)[:200])
        probs = led.check(requests=wc["requests"], worst_tokens=wc["tokens"], worst_usd=wc["usd"], day=_day(S + 600),
                          now=time.time(), account_24h_tokens=acc)
        if probs:
            _append(d / "windows.jsonl", {"window": i, "start_ts": S, "status": "blocked", "why": probs})
            led.note(kind="stop", window=i, reason=probs)
            raise Blocked(f"window {i}: {probs}")
        prefix = d / "windows" / f"w{i:02d}"
        meta = launch_window(cfg, i, S, prefix)
        ev = _jsonl(Path(f"{prefix}.requests.jsonl"))
        led.record(ev, day=_day(S))
        summ = window_summary(ev, _jsonl(Path(f"{prefix}.samples.jsonl")), meta, cfg) if not meta.get("crashed") else None
        status = "completed"
        if meta.get("crashed"):
            status = "crashed"
        elif meta.get("stop_reason") or meta.get("phase_abort"):
            status = "aborted"
        _append(d / "windows.jsonl", {"window": i, "start_ts": S, "status": status, "account_24h_tokens_before": acc,
                                       "meta": {k: meta.get(k) for k in ("stop_reason", "phase_abort", "n_sent", "n_cap_skipped",
                                                                          "dispatcher_start_late_s", "drain_incomplete")},
                                       "summary": summ, "completed_utc": datetime.now(timezone.utc).isoformat()})
        print(f"[P3] w{i:02d} {datetime.fromtimestamp(S, timezone.utc):%H:%M}Z {status} "
              + (f"base_ttft_p50={summ['baseline']['ttft_ms']['p50']} fixed_ttft_p50={summ['fixed']['ttft_ms']['p50']} "
                 f"err={summ['fixed']['n_429']}/{summ['fixed']['n_503']}" if summ else ""), flush=True)
        if meta.get("stop_reason"):
            led.note(kind="stop", window=i, reason=meta["stop_reason"])
            raise Blocked(f"hard stop: {meta['stop_reason']}")
        aborted_run = aborted_run + 1 if status != "completed" else 0
        if aborted_run >= cfg["safety"]["stop_campaign_after_aborted_windows"]:
            raise Blocked(f"{aborted_run} consecutive aborted windows")
        _wait(S + cfg["window"]["cloudwatch_fetch_after_s"])
        try:
            rows = cw_fetch(cfg, S - 120, S + 900, s)
            (d / "cloudwatch").mkdir(parents=True, exist_ok=True)
            (d / "cloudwatch" / f"w{i:02d}.json").write_text(json.dumps(rows))
            led.s["cloudwatch_usd"] += len(cw_queries(cfg)) * cfg["cloudwatch_usd_per_metric"]
            led.save()
        except Exception as exc:  # noqa: BLE001 - CloudWatch must never stop the measurement
            led.note(kind="cloudwatch_error", window=i, error=str(exc)[:200])
    return {"windows": len(_jsonl(d / "windows.jsonl"))}


def status(cfg: dict) -> dict:
    d = run_dir(cfg)
    rows = _jsonl(d / "windows.jsonl")
    led = Ledger(d / "ledger.json", cfg)
    return {"approval": {s: approval_problems(cfg, s) for s in ("calibrate", "campaign")},
            "calibration": json.loads((d / "calibration.json").read_text()) if (d / "calibration.json").exists() else None,
            "windows": {st: sum(r["status"] == st for r in rows) for st in ("completed", "missed", "aborted", "crashed", "blocked")},
            "ledger": {k: led.s[k] for k in ("requests", "input_tokens", "output_tokens", "bedrock_usd", "cloudwatch_usd")},
            "total_usd_now": led.total_usd(time.time())}


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["preflight", "calibrate", "campaign", "status"])
    a = ap.parse_args(argv)
    cfg = load_config(CONFIG)
    try:
        if a.cmd == "status":
            print(json.dumps(status(cfg), indent=1, default=str))
        elif a.cmd == "preflight":
            out = preflight(cfg)
            print(json.dumps(out, indent=1, default=str))
            return 0 if out["ok"] else 2
        elif a.cmd == "calibrate":
            print(json.dumps(calibrate(cfg), indent=1, default=str))
        else:
            print(json.dumps(campaign(cfg), indent=1, default=str))
        return 0
    except Blocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
