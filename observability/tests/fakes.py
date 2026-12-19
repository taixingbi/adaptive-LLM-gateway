"""Synthetic AWS fakes for offline tests (no network). Every value here is synthetic."""

from __future__ import annotations

from datetime import datetime, timezone

T0 = 1797800000 - 1797800000 % 3600      # a fixed, hour-aligned synthetic "now" baseline (2026-12-20)
MODEL = "us.amazon.nova-micro-v1:0"
CLAUDE = "us.anthropic.claude-sonnet-4-6"


class _Pager:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kw):
        return iter(self.pages(**kw))


class FakeCloudWatch:
    """data: {(model, metric): {ts: value}}; returns at most `page` datapoints per call (NextToken pagination)."""

    def __init__(self, data, page=50, models=(MODEL, CLAUDE), active=(MODEL,), fail=False):
        self.data, self.page, self.models, self.active, self.fail = data, page, models, active, fail
        self.requests = []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy=None, NextToken=None):
        if self.fail:
            raise ConnectionError("synthetic network failure")
        s, e = int(StartTime.timestamp()), int(EndTime.timestamp())
        if NextToken is None:
            self.requests.append((s, e, MetricDataQueries[0]["MetricStat"]["Period"]))
        flat = []
        for q in MetricDataQueries:
            ms = q["MetricStat"]
            model = ms["Metric"]["Dimensions"][0]["Value"]
            p = ms["Period"]
            pts = {}
            for ts, v in self.data.get((model, ms["Metric"]["MetricName"]), {}).items():
                if s <= ts < e:
                    b = ts - ts % p
                    pts[b] = pts.get(b, 0.0) + v
            flat += [(q["Label"], ts, v) for ts, v in sorted(pts.items())]
        off = int(NextToken or 0)
        chunk = flat[off:off + self.page]
        res = {}
        for label, ts, v in chunk:
            r = res.setdefault(label, {"Label": label, "Timestamps": [], "Values": []})
            r["Timestamps"].append(datetime.fromtimestamp(ts, timezone.utc))
            r["Values"].append(v)
        out = {"MetricDataResults": list(res.values())}
        if off + self.page < len(flat):
            out["NextToken"] = str(off + self.page)
        return out

    def get_paginator(self, name):
        assert name == "list_metrics"

        def pages(**kw):
            if self.fail:
                raise ConnectionError("synthetic network failure")
            names = self.active if kw.get("RecentlyActive") else self.models
            ms = [{"Namespace": "AWS/Bedrock", "MetricName": "Invocations", "Dimensions": [{"Name": "ModelId", "Value": m}]} for m in names]
            ms += [{"Namespace": "AWS/Bedrock", "MetricName": "Invocations",
                    "Dimensions": [{"Name": "ProjectId", "Value": "default"}, {"Name": "ModelId", "Value": m}]} for m in names]
            return [{"Metrics": ms[:2]}, {"Metrics": ms[2:]}]
        return _Pager(pages)


class FakeQuotas:
    ROWS = [
        {"QuotaCode": "L-DC7FF66C", "QuotaName": "Cross-region model inference tokens per minute for Amazon Nova Micro", "Value": 8000000.0},
        {"QuotaCode": "L-3F110E0F", "QuotaName": "Cross-region model inference requests per minute for Amazon Nova Micro", "Value": 4000.0},
        {"QuotaCode": "L-CFA4FA0D", "QuotaName": "On-demand model inference tokens per minute for Amazon Nova Micro", "Value": 4000000.0},
        {"QuotaCode": "L-AA71BFED", "QuotaName": "(Model customization) Sum of on demand custom model deployment tokens per minute for Amazon Nova Micro", "Value": 4000000.0},
        {"QuotaCode": "L-15B8E632", "QuotaName": "Cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.6", "Value": 6000000.0},
        {"QuotaCode": "L-X1M", "QuotaName": "Cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.6 1M Context Length", "Value": 1000000.0},
        {"QuotaCode": "L-RPMS46", "QuotaName": "Cross-region model inference requests per minute for Anthropic Claude Sonnet 4.6", "Value": 10000.0},
    ]

    def get_paginator(self, name):
        rows = self.ROWS
        return _Pager(lambda **kw: [{"Quotas": rows[:3]}, {"Quotas": rows[3:]}])


class FakeBedrock:
    def list_foundation_models(self):
        return {"modelSummaries": [
            {"modelId": "amazon.nova-micro-v1:0", "providerName": "Amazon", "modelName": "Nova Micro"},
            {"modelId": "anthropic.claude-sonnet-4-6", "providerName": "Anthropic", "modelName": "Claude Sonnet 4.6"},
        ]}


class FakeSTS:
    def __init__(self, account="751605536513"):
        self.account = account

    def get_caller_identity(self):
        return {"Account": self.account, "Arn": f"arn:aws:sts::{self.account}:assumed-role/ResearchAdmin/test"}


class FakeSession:
    def __init__(self, cw, account="751605536513"):
        self.c = {"cloudwatch": cw, "service-quotas": FakeQuotas(), "bedrock": FakeBedrock(), "sts": FakeSTS(account)}

    def client(self, svc):
        return self.c[svc]


def series(start, minutes, inv=10, inp=500, out=100, cw_est=None, step=60):
    """Synthetic per-minute data for MODEL: {(model, metric): {ts: v}}."""
    d = {}
    for i in range(minutes):
        ts = start + i * step
        for m, v in (("Invocations", inv), ("InputTokenCount", inp), ("OutputTokenCount", out)):
            d.setdefault((MODEL, m), {})[ts] = float(v)
        if cw_est is not None:
            d.setdefault((MODEL, "EstimatedTPMQuotaUsage"), {})[ts] = float(cw_est)
    return d


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t
