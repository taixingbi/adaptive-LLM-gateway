"""Passive CloudWatch reporting-delay measurement (read-only, no Bedrock traffic).

Runs beside the overnight pipeline and polls a few AWS/Bedrock metrics for the
inference-profile dimension every `every_s` seconds. The pipeline's own
traffic is the signal, so no extra requests contaminate E1-L. For every
(metric, minute) it records each value seen with its fetch time, which gives:

- first_seen_s: first fetch that returned the minute, minus the minute's end
  (upper bound on the reporting delay; resolution = polling interval);
- settled_s: first fetch that returned the minute's final value, minus the
  minute's end (CloudWatch revises partial minutes as late data arrives).

Cost: GetMetricData is billed per metric requested ($0.01 / 1,000 metrics).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from slc.reservation.cloudwatch import _q

METRICS = ("Invocations", "InvocationThrottles", "InputTokenCount", "OutputTokenCount", "EstimatedTPMQuotaUsage")
USD_PER_METRIC = 0.01 / 1000


def queries(model_id: str, period_s: int = 60) -> list[dict]:
    dims = [{"Name": "ModelId", "Value": model_id}]
    return [_q(f"profile_{m}", m, dims, period_s, "Sum") for m in METRICS]


def delays(rows: list[dict], period_s: int = 60) -> list[dict]:
    """Per (label, minute): first-seen and settled delay in seconds after the minute ends."""
    by: dict[tuple[str, str], list[tuple[datetime, float]]] = {}
    for r in rows:
        by.setdefault((r["label"], r["period_start"]), []).append((datetime.fromisoformat(r["fetched_at"]), r["value"]))
    out = []
    for (label, start), seen in sorted(by.items()):
        seen.sort()
        end = datetime.fromisoformat(start) + timedelta(seconds=period_s)
        final = seen[-1][1]
        settled_at = next(t for t, v in seen if v == final and all(v2 == final for t2, v2 in seen if t2 >= t))
        out.append({"label": label, "period_start": start, "final_value": final, "n_fetches": len(seen),
                    "first_value": seen[0][1], "revised": len({v for _, v in seen}) > 1,
                    "first_seen_s": (seen[0][0] - end).total_seconds(), "settled_s": (settled_at - end).total_seconds()})
    return out


def run(client, model_id: str, out: Path, *, stop, every_s: float = 20.0, lookback_min: int = 20,
        sleep=time.sleep) -> dict:  # pragma: no cover - AWS
    q = queries(model_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    n_metric_requests = 0
    while not stop():
        now = datetime.now(timezone.utc)
        resp = client.get_metric_data(MetricDataQueries=q, StartTime=now - timedelta(minutes=lookback_min), EndTime=now,
                                      ScanBy="TimestampAscending")
        n_metric_requests += len(q)
        with out.open("a", encoding="utf-8") as fh:
            for r in resp.get("MetricDataResults", []):
                for ts, val in zip(r.get("Timestamps", []), r.get("Values", [])):
                    fh.write(json.dumps({"record_type": "cloudwatch", "label": r.get("Label"), "period_start": ts.isoformat(),
                                         "value": val, "status": r.get("StatusCode"), "fetched_at": now.isoformat()}) + "\n")
        sleep(every_s)
    return {"metrics_requested": n_metric_requests, "cost_usd": n_metric_requests * USD_PER_METRIC}
