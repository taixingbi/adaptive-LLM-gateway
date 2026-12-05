"""Reconcile client-observed 503s with Bedrock's own per-minute CloudWatch error metrics,
and read today's account-wide token usage (for the new campaign's budget).

    python -m slc.capacity.cw_reconcile fetch   # GetMetricData, ~30 metric-series, < $0.001
    python -m slc.capacity.cw_reconcile compare # offline: raw 503s per minute vs InvocationServerErrors

Read-only AWS calls (CloudWatch GetMetricData). No inference.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from slc.capacity.evidence import WINDOW2_ROOT
from slc.paths import RUNS_DIR, SUMMARIES_DIR
from slc.reservation.cloudwatch import NAMESPACE, dimension_variants

OUT_RAW = RUNS_DIR / "capacity" / "p0" / "cw_reconcile.jsonl"
OUT_SUM = SUMMARIES_DIR / "capacity" / "p0_cw_reconcile.json"
MODEL_ID = "us.amazon.nova-micro-v1:0"
METRICS = ("Invocations", "InvocationServerErrors", "InvocationClientErrors", "InvocationThrottles", "InputTokenCount",
           "OutputTokenCount")
W2_START = datetime(2026, 12, 5, 12, 25, tzinfo=timezone.utc)
W2_END = datetime(2026, 12, 5, 18, 30, tzinfo=timezone.utc)


def queries(period_s: int) -> list[dict]:
    qs = []
    for vname, dims in dimension_variants(MODEL_ID):
        for m in METRICS:
            qs.append({"Id": f"m_{vname}_{m}".lower(), "Label": f"{vname}_{m}",
                       "MetricStat": {"Metric": {"Namespace": NAMESPACE, "MetricName": m, "Dimensions": dims},
                                      "Period": period_s, "Stat": "Sum"}, "ReturnData": True})
    return qs


def fetch(cw, start: datetime, end: datetime, period_s: int, tag: str) -> list[dict]:  # pragma: no cover - AWS
    rows, token = [], None
    while True:
        kw = {"MetricDataQueries": queries(period_s), "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
        if token:
            kw["NextToken"] = token
        r = cw.get_metric_data(**kw)
        for res in r["MetricDataResults"]:
            for ts, v in zip(res["Timestamps"], res["Values"]):
                rows.append({"tag": tag, "label": res["Label"], "period_start": ts.isoformat(), "value": v, "period_s": period_s})
        token = r.get("NextToken")
        if not token:
            return rows


def do_fetch() -> int:  # pragma: no cover - AWS
    import boto3

    s = boto3.Session(profile_name="research-admin", region_name="us-east-1")
    cw = s.client("cloudwatch")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    day0 = now.replace(hour=0, minute=0)
    rows = fetch(cw, W2_START, W2_END, 60, "window2_per_minute")
    rows += fetch(cw, day0, now, 3600, "today_utc_hourly")
    rows += fetch(cw, now - timedelta(hours=24), now, 3600, "rolling24h_hourly")
    OUT_RAW.parent.mkdir(parents=True, exist_ok=True)
    with OUT_RAW.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    print(f"{len(rows)} datapoints -> {OUT_RAW}; queries per call {len(queries(60))} x 3 calls")
    return 0


def compare(raw: Path = OUT_RAW, root: Path = WINDOW2_ROOT) -> dict:
    rows = [json.loads(x) for x in raw.open(encoding="utf-8")]
    pm = [r for r in rows if r["tag"] == "window2_per_minute"]
    series: dict[str, dict[str, float]] = {}
    for r in pm:
        series.setdefault(r["label"], {})[r["period_start"][:16]] = r["value"]
    client503, client_all = Counter(), Counter()
    for p in root.rglob("*.jsonl"):
        if p.name not in {"requests.jsonl", "warmup.jsonl"}:
            continue
        for line in p.open(encoding="utf-8"):
            e = json.loads(line)
            m = datetime.fromtimestamp(e["start_ts"], timezone.utc).isoformat()[:16]
            client_all[m] += 1
            if e.get("error_code") == "ServiceUnavailableException":
                client503[m] += 1
    mins = sorted(client503)
    table = [{"minute_utc": m, "client_503": client503[m],
              **{lab: series.get(lab, {}).get(m) for lab in ("profile_InvocationServerErrors", "account_InvocationServerErrors",
                                                              "profile_InvocationClientErrors", "profile_InvocationThrottles",
                                                              "profile_Invocations")}} for m in mins]
    tot = lambda lab: sum(series.get(lab, {}).values())  # noqa: E731
    today = {r["label"]: 0.0 for r in rows if r["tag"] == "today_utc_hourly"}
    for r in rows:
        if r["tag"] == "today_utc_hourly":
            today[r["label"]] += r["value"]
    roll = {}
    for r in rows:
        if r["tag"] == "rolling24h_hourly":
            roll[r["label"]] = roll.get(r["label"], 0.0) + r["value"]
    out = {"minutes_with_client_503": table, "client_503_total": sum(client503.values()),
           "window2_totals": {lab: tot(lab) for lab in sorted(series)},
           "client_requests_in_window_files": sum(client_all.values()),
           "today_utc_totals": today, "rolling24h_totals": roll}
    OUT_SUM.parent.mkdir(parents=True, exist_ok=True)
    OUT_SUM.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":  # pragma: no cover
    if sys.argv[1:] == ["fetch"]:
        raise SystemExit(do_fetch())
    print(json.dumps(compare(), indent=1))
