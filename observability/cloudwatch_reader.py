"""Read-only Bedrock metrics source: CloudWatch AWS/Bedrock (per ModelId, account-wide), Service Quotas, Bedrock catalog.

The spec asked for an existing DynamoDB metrics table; none exists in the research account (only another project's
`tiny-mipp-jobs`). With the owner's decision (2026-12-19) the dashboard reads the same metrics from CloudWatch, where
Bedrock publishes them. AWS calls used (all reads): sts:GetCallerIdentity, cloudwatch:ListMetrics,
cloudwatch:GetMetricData, servicequotas:ListServiceQuotas, bedrock:ListFoundationModels. No Bedrock inference.

Incremental reads: minutes older than FINAL_S are cached per (region, model) as a contiguous final range; only the
uncovered part and the recent FINAL_S lookback are queried again, so late CloudWatch corrections inside the lookback
replace earlier values (dedupe by model, region, ts) and 10-s polling never re-reads history.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from metrics import FINAL_S, METRICS, Minute, build_minutes, match_quotas

RETENTION_60S = 15 * 86400          # CloudWatch keeps 60-s data for 15 days, 300-s data for 63 days
RECENT_TTL_S = 20                   # micro-cache for the recent window: at most ~3 CloudWatch reads/min per selection
MODELS_TTL_S = 600
QUOTAS_TTL_S = 3600


class SourceError(RuntimeError):
    """The metrics source could not be read (credentials, network, throttling)."""


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


class CloudWatchReader:
    def __init__(self, regions: list[str], account: str | None = None, profile: str | None = None,
                 session_factory=None, clock=time.time) -> None:
        self.regions, self.account, self.clock = regions, account, clock
        if session_factory is None:
            import boto3

            def session_factory(region):
                return boto3.session.Session(profile_name=profile, region_name=region)
        self._sf = session_factory
        self._clients: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()
        self._ttl: dict[tuple, tuple[float, object]] = {}
        self._final: dict[tuple[str, str], dict] = {}      # (region, model) -> {"c0", "c1", "rows": {ts: Minute}}
        self._recent: dict[tuple[str, str], tuple[float, int, int, list[Minute]]] = {}
        self.calls = {"get_metric_data": 0, "list_metrics": 0}

    # ------------------------------------------------------------------------------------------------ plumbing
    def client(self, region: str, svc: str):
        k = (region, svc)
        with self._lock:
            if k not in self._clients:
                self._clients[k] = self._sf(region).client(svc)
            return self._clients[k]

    def _cached(self, key: tuple, ttl: float, fn):
        now = self.clock()
        hit = self._ttl.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._ttl[key] = (now, val)
        return val

    def _wrap(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except SourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - any AWS/network failure is a source error for the API
            raise SourceError(f"{type(exc).__name__}: {str(exc)[:300]}") from exc

    def identity(self) -> dict:
        def get():
            r = self.client(self.regions[0], "sts").get_caller_identity()
            return {"account": r["Account"], "arn": r["Arn"]}
        ident = self._wrap(self._cached, ("identity",), 3600, get)
        if self.account and ident["account"] != self.account:
            raise SourceError(f"credentials belong to account {ident['account']}, not the research account {self.account}")
        return ident

    # ------------------------------------------------------------------------------------------------ catalog
    def models(self, region: str) -> list[dict]:
        def get():
            cw = self.client(region, "cloudwatch")
            names, active = set(), set()
            for recent, bucket in ((None, names), ("PT3H", active)):
                kw = {"Namespace": "AWS/Bedrock", "MetricName": "Invocations"} | ({"RecentlyActive": recent} if recent else {})
                for page in cw.get_paginator("list_metrics").paginate(**kw):
                    self.calls["list_metrics"] += 1
                    for m in page["Metrics"]:
                        d = m["Dimensions"]
                        if len(d) == 1 and d[0]["Name"] == "ModelId":
                            bucket.add(d[0]["Value"])
            return sorted(({"model": n, "active_3h": n in active} for n in names | active),
                          key=lambda x: (not x["active_3h"], x["model"]))
        return self._wrap(self._cached, ("models", region), MODELS_TTL_S, get)

    def catalog(self, region: str) -> dict[str, dict]:
        def get():
            r = self.client(region, "bedrock").list_foundation_models()
            return {m["modelId"]: {"providerName": m["providerName"], "modelName": m["modelName"]} for m in r["modelSummaries"]}
        return self._wrap(self._cached, ("catalog", region), QUOTAS_TTL_S, get)

    def quota_rows(self, region: str) -> list[dict]:
        def get():
            sq = self.client(region, "service-quotas")
            return [{"QuotaCode": q["QuotaCode"], "QuotaName": q["QuotaName"], "Value": q["Value"]}
                    for p in sq.get_paginator("list_service_quotas").paginate(ServiceCode="bedrock") for q in p["Quotas"]]
        return self._wrap(self._cached, ("quotas", region), QUOTAS_TTL_S, get)

    def quotas(self, region: str, model: str) -> dict:
        return match_quotas(model, self.catalog(region), self.quota_rows(region))

    # ------------------------------------------------------------------------------------------------ metrics
    def _fetch(self, region: str, model: str, start: int, end: int, period: int) -> dict[str, dict[int, float]]:
        if end <= start:
            return {}
        cw = self.client(region, "cloudwatch")
        qs = [{"Id": f"m{i}", "Label": name,
               "MetricStat": {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": name,
                                         "Dimensions": [{"Name": "ModelId", "Value": model}]},
                              "Period": period, "Stat": "Sum"}} for i, name in enumerate(METRICS)]
        raw: dict[str, dict[int, float]] = {}
        kw = {"MetricDataQueries": qs, "StartTime": _dt(start), "EndTime": _dt(end), "ScanBy": "TimestampAscending"}
        while True:
            r = cw.get_metric_data(**kw)
            self.calls["get_metric_data"] += 1
            for res in r["MetricDataResults"]:
                d = raw.setdefault(res["Label"], {})
                for t, v in zip(res["Timestamps"], res["Values"]):
                    d[int(t.timestamp())] = float(v)
            if not r.get("NextToken"):
                return raw
            kw["NextToken"] = r["NextToken"]

    def _rows(self, region, model, start, end, period) -> list[Minute]:
        raw = self._wrap(self._fetch, region, model, start, end, period)
        return build_minutes(model, region, raw, start, end, self.clock(), granularity_s=period)

    def minutes(self, region: str, model: str, start: int, end: int) -> list[Minute]:
        """Records for [start, end): 300-s periods older than CloudWatch's 60-s retention, 60-s periods after."""
        now = self.clock()
        start, end = int(start), int(min(end, now + 60))
        edge = int(now - RETENTION_60S) // 300 * 300 + 600              # first ts with guaranteed 60-s data
        out: list[Minute] = []
        if start < edge:
            s5, e5 = start - start % 300, min(end, edge)
            out += self._wrap(self._cached, ("p300", region, model, s5, e5), QUOTAS_TTL_S,
                              lambda: self._rows(region, model, s5, e5, 300))
            start = e5
        if start >= end:
            return out
        start -= start % 60
        k = (region, model)
        fin_edge = int(now - FINAL_S) // 60 * 60
        # final part: contiguous cache [c0, c1)
        fe = min(end, fin_edge)
        if start < fe:
            c = self._final.get(k)
            if not c or not (c["c0"] <= start <= c["c1"]):
                c = {"c0": start, "c1": start, "rows": {}}
                self._final[k] = c
            if c["c1"] < fe:
                for m in self._rows(region, model, c["c1"], fe, 60):
                    c["rows"][m.ts] = m                                # replaces any earlier version
                c["c1"] = fe
            out += [c["rows"][t] for t in range(start, fe, 60) if t in c["rows"]]
        # recent part: always re-read (late-arriving corrections), micro-cached
        rs = max(start, fin_edge)
        if rs < end:
            hit = self._recent.get(k)
            if hit and now - hit[0] < RECENT_TTL_S and hit[1] <= rs:   # newer, uncovered minutes are pending anyway
                rows = hit[3]
            else:
                rows = self._rows(region, model, rs, end, 60)
                self._recent[k] = (now, rs, end, rows)
            out += [m for m in rows if rs <= m.ts < end]
        dedup = {m.key(): m for m in out}                             # later (fresher) records win
        return [dedup[key] for key in sorted(dedup, key=lambda x: x[2])]

    def latest(self, region: str, model: str) -> dict:
        now = self.clock()
        rows = self.minutes(region, model, int(now - 86400), int(now))
        data = [m for m in rows if m.state == "data"]
        settled = [m for m in rows if m.state != "pending"]
        return {"latest_data": data[-1] if data else None, "current": settled[-1] if settled else None}
