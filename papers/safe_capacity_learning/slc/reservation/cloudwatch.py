"""CloudWatch AWS/Bedrock collector.

Metric names are from docs.aws.amazon.com/bedrock/latest/userguide/monitoring-cw.html.
AWS does not document (a) the ModelId value used for cross-region inference
profile calls, or (b) the reporting delay. The collector therefore queries
every candidate dimension, and records `fetched_at` on every observation so
the delay can be measured (first appearance minus end of the minute).

CloudWatch values are per-period aggregates (Sum over 60 s here). They are
never interpreted as instantaneous reservation balances. AWS itself states
that EstimatedTPMQuotaUsage "does not reflect the reservation-based token
consumption that drives throttling decisions".
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAMESPACE = "AWS/Bedrock"
SUM_METRICS = (
    "Invocations",
    "InvocationThrottles",
    "InvocationClientErrors",
    "InvocationServerErrors",
    "InputTokenCount",
    "OutputTokenCount",
    "CacheReadInputTokenCount",
    "CacheWriteInputTokenCount",
    "EstimatedTPMQuotaUsage",
)
LATENCY_METRICS = ("TimeToFirstToken", "InvocationLatency")
LATENCY_STATS = ("Average", "p99")


def dimension_variants(model_id: str) -> list[tuple[str, list[dict]]]:
    """Candidate dimensions: profile ID, base model ID, and account-wide (none)."""
    base = model_id.split(".", 1)[1] if model_id.startswith(("us.", "eu.", "apac.", "global.")) else model_id
    variants = [("profile", [{"Name": "ModelId", "Value": model_id}])]
    if base != model_id:
        variants.append(("base_model", [{"Name": "ModelId", "Value": base}]))
    variants.append(("account", []))
    return variants


def build_queries(model_id: str, period_s: int = 60) -> list[dict]:
    queries = []
    for vname, dims in dimension_variants(model_id):
        for metric in SUM_METRICS:
            queries.append(_q(f"{vname}_{metric}", metric, dims, period_s, "Sum"))
        for metric in LATENCY_METRICS:
            for stat in LATENCY_STATS:
                queries.append(_q(f"{vname}_{metric}_{stat}", metric, dims, period_s, stat))
    return queries


def _q(qid: str, metric: str, dims: list[dict], period_s: int, stat: str) -> dict:
    safe = "m_" + "".join(c if c.isalnum() else "_" for c in qid).lower()
    return {
        "Id": safe,
        "Label": qid,
        "MetricStat": {
            "Metric": {"Namespace": NAMESPACE, "MetricName": metric, "Dimensions": dims},
            "Period": period_s,
            "Stat": stat,
        },
        "ReturnData": True,
    }


@dataclass
class CloudWatchCollector:
    client: object  # boto3 cloudwatch client (source region, us-east-1)
    model_id: str
    out_path: Path
    period_s: int = 60

    def fetch(self, start: datetime, end: datetime) -> list[dict]:
        """One GetMetricData sweep; appends raw observations with fetched_at."""
        queries = build_queries(self.model_id, self.period_s)
        fetched_at = datetime.now(timezone.utc)
        rows: list[dict] = []
        for i in range(0, len(queries), 500):  # API limit 500 queries per call
            token = None
            while True:
                kwargs = {"MetricDataQueries": queries[i : i + 500], "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
                if token:
                    kwargs["NextToken"] = token
                resp = self.client.get_metric_data(**kwargs)
                for r in resp.get("MetricDataResults", []):
                    for ts, val in zip(r.get("Timestamps", []), r.get("Values", [])):
                        rows.append(
                            {
                                "record_type": "cloudwatch",
                                "label": r.get("Label"),
                                "period_start": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                                "value": val,
                                "status": r.get("StatusCode"),
                                "fetched_at": fetched_at.isoformat(),
                            }
                        )
                token = resp.get("NextToken")
                if not token:
                    break
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        with self.out_path.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        return rows

    def poll(self, start: datetime, until: datetime, *, every_s: float = 60.0, sleep=time.sleep) -> None:  # pragma: no cover - AWS
        while datetime.now(timezone.utc) < until:
            self.fetch(start - timedelta(minutes=2), datetime.now(timezone.utc))
            sleep(every_s)


def reporting_delays(rows: list[dict], period_s: int = 60) -> list[float]:
    """Seconds from end of each period to the first fetch that returned it."""
    first: dict[tuple[str, str], datetime] = {}
    for r in rows:
        key = (r["label"], r["period_start"])
        f = datetime.fromisoformat(r["fetched_at"])
        if key not in first or f < first[key]:
            first[key] = f
    out = []
    for (_, start), f in first.items():
        end = datetime.fromisoformat(start) + timedelta(seconds=period_s)
        out.append((f - end).total_seconds())
    return sorted(out)


def per_minute_series(rows: list[dict], label: str) -> dict[str, float]:
    """Latest value seen for each period (values can be revised as data arrives)."""
    latest: dict[str, tuple[str, float]] = {}
    for r in rows:
        if r["label"] != label:
            continue
        prev = latest.get(r["period_start"])
        if prev is None or r["fetched_at"] >= prev[0]:
            latest[r["period_start"]] = (r["fetched_at"], r["value"])
    return {k: v for k, (_, v) in sorted(latest.items())}
