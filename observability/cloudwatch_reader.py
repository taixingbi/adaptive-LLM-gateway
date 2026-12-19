"""Read-only Bedrock metrics source: CloudWatch AWS/Bedrock, Service Quotas, Bedrock model catalog.

Data-reader contract (the API layer depends only on this; a DynamoDB reader can implement the same methods - see
docs/ARCHITECTURE.md): identity(), models(region), quotas(region, model), quota_history(region, code),
minutes(region, model, start, end) -> list[Minute], latest(region, model), account_errors(region, start, end),
status().

AWS calls (all reads; enforced by ALLOWED_SERVICES): sts:GetCallerIdentity, cloudwatch:ListMetrics,
cloudwatch:GetMetricData, servicequotas:ListServiceQuotas, servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota,
bedrock:ListFoundationModels. No bedrock-runtime client is ever created, so no inference is possible.

Caching (all thread-safe; ThreadingHTTPServer serves several tabs concurrently):
  * final periods (older than FINAL_S) are kept per (region, model, period) as one contiguous range [c0, c1); only
    the uncovered part is queried; rows older than CACHE_MAX_AGE_S are pruned;
  * the recent FINAL_S window is re-read at most every RECENT_TTL_S (late CloudWatch corrections replace earlier
    values; dedupe by model, region, ts). Dashboard refresh (10 s) is decoupled from CloudWatch publication (1 min).
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from metrics import ERROR_METRICS, FINAL_S, METRICS, Minute, build_minutes, match_quotas

RETENTION_60S = 15 * 86400          # CloudWatch keeps 60-s data for 15 days, 300-s data for 63 days
RECENT_TTL_S = 30                   # recent window re-read at most twice a minute per (region, model)
MODELS_TTL_S = 600
QUOTAS_TTL_S = 3600
IDENTITY_TTL_S = 60                 # short, so expired credentials surface in /api/health within a minute
HINT_MAX_AGE_S = 120                # recent rows older than FINAL_S - this were already settled when fetched
ACCOUNT_ERRORS_TTL_S = 120          # window error totals; a 2-min lag on a multi-hour total is immaterial
CACHE_MAX_AGE_S = 32 * 86400
ALLOWED_SERVICES = frozenset({"cloudwatch", "sts", "service-quotas", "bedrock"})   # never "bedrock-runtime"


class SourceError(RuntimeError):
    """The metrics source could not be read. kind: credentials | throttled | access_denied | network | source."""

    def __init__(self, msg: str, kind: str = "source") -> None:
        super().__init__(msg)
        self.kind = kind


def classify(exc: Exception) -> SourceError:
    code = ""
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code", "")
    name = type(exc).__name__
    text = f"{code or name}: {str(exc)[:300]}"
    if code in ("ExpiredToken", "ExpiredTokenException", "RequestExpired", "InvalidClientTokenId", "UnrecognizedClientException") \
            or name in ("NoCredentialsError", "TokenRetrievalError", "UnauthorizedSSOTokenError", "CredentialRetrievalError"):
        return SourceError(f"AWS credentials expired or invalid ({text}); refresh the research-admin session", "credentials")
    if code in ("Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded"):
        return SourceError(f"AWS API throttled ({text})", "throttled")
    if code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
        return SourceError(f"access denied ({text})", "access_denied")
    if name in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionError", "ConnectionClosedError", "TimeoutError"):
        return SourceError(f"network error ({text})", "network")
    return SourceError(text, "source")


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


class CloudWatchReader:
    def __init__(self, regions: list[str], account: str | None = None, profile: str | None = None,
                 session_factory=None, clock=time.time) -> None:
        self.regions, self.account, self.clock = regions, account, clock
        self._client_config = None
        if session_factory is None:
            import boto3
            from botocore.config import Config

            self._client_config = Config(connect_timeout=5, read_timeout=15, retries={"mode": "standard", "max_attempts": 3})

            def session_factory(region):
                return boto3.session.Session(profile_name=profile, region_name=region)
        self._sf = session_factory
        self._clients: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()                       # guards the dicts below and the per-key lock table
        self._key_locks: dict[tuple, threading.Lock] = {}
        self._ttl: OrderedDict[tuple, tuple[float, object]] = OrderedDict()
        self._final: dict[tuple[str, str, int], dict] = {}  # (region, model, period) -> {"c0", "c1", "rows"}
        self._recent: dict[tuple[str, str], tuple[float, int, int, list[Minute]]] = {}
        self.calls = {"get_metric_data": 0, "metrics_requested": 0, "list_metrics": 0, "other": 0}
        self.last_error: dict | None = None
        self.last_success: float | None = None

    # ------------------------------------------------------------------------------------------------ plumbing
    def _klock(self, key: tuple) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                lk = self._key_locks[key] = threading.Lock()
            return lk

    def client(self, region: str, svc: str):
        if svc not in ALLOWED_SERVICES:
            raise PermissionError(f"service {svc!r} is not allowed (read-only dashboard; no inference)")
        k = (region, svc)
        with self._lock:
            if k not in self._clients:
                sess = self._sf(region)
                self._clients[k] = sess.client(svc, config=self._client_config) if self._client_config else sess.client(svc)
            return self._clients[k]

    def _cached(self, key: tuple, ttl: float, fn, max_entries: int = 256):
        with self._klock(("ttl",) + key):
            now = self.clock()
            with self._lock:
                hit = self._ttl.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
            val = fn()
            with self._lock:
                self._ttl[key] = (now, val)
                self._ttl.move_to_end(key)
                while len(self._ttl) > max_entries:
                    self._ttl.popitem(last=False)
            return val

    def _call(self, fn, *a, **kw):
        try:
            out = fn(*a, **kw)
        except SourceError as exc:
            self.last_error = {"utc": self.clock(), "kind": exc.kind, "error": str(exc)}
            raise
        except PermissionError:
            raise
        except Exception as exc:  # noqa: BLE001 - any AWS/network failure is a classified source error
            err = classify(exc)
            self.last_error = {"utc": self.clock(), "kind": err.kind, "error": str(err)}
            raise err from exc
        self.last_success = self.clock()
        return out

    def status(self) -> dict:
        return {"last_success": self.last_success, "last_error": self.last_error, "calls": dict(self.calls)}

    def identity(self) -> dict:
        def get():
            self.calls["other"] += 1
            r = self.client(self.regions[0], "sts").get_caller_identity()
            return {"account": r["Account"], "arn": r["Arn"]}
        ident = self._call(self._cached, ("identity",), IDENTITY_TTL_S, get)
        if self.account and ident["account"] != self.account:
            raise SourceError(f"credentials belong to account {ident['account']}, not the research account {self.account}", "credentials")
        if ":root" in ident["arn"]:
            raise SourceError("root credentials are not allowed", "credentials")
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
        return self._call(self._cached, ("models", region), MODELS_TTL_S, get)

    def catalog(self, region: str) -> dict[str, dict]:
        def get():
            self.calls["other"] += 1
            r = self.client(region, "bedrock").list_foundation_models()
            return {m["modelId"]: {"providerName": m["providerName"], "modelName": m["modelName"]} for m in r["modelSummaries"]}
        return self._call(self._cached, ("catalog", region), QUOTAS_TTL_S, get)

    def quota_rows(self, region: str) -> list[dict]:
        def get():
            self.calls["other"] += 1
            sq = self.client(region, "service-quotas")
            return [{"QuotaCode": q["QuotaCode"], "QuotaName": q["QuotaName"], "Value": q["Value"]}
                    for p in sq.get_paginator("list_service_quotas").paginate(ServiceCode="bedrock", PaginationConfig={"PageSize": 100})
                    for q in p["Quotas"]]                             # 1,100+ Bedrock quotas: 28 pages (~5 s) instead of 138 (~18 s)
        return self._call(self._cached, ("quotas", region), QUOTAS_TTL_S, get)

    def warm(self, region: str) -> None:
        """Fill the slow, rarely-changing caches (models, catalog, quotas) in the background at server start."""
        def run():
            for f in (self.identity, lambda: self.models(region), lambda: self.catalog(region), lambda: self.quota_rows(region)):
                try:
                    f()
                except Exception:  # noqa: BLE001 - surfaced later through the API and /api/health
                    pass
        threading.Thread(target=run, name="warm-cache", daemon=True).start()

    def quotas(self, region: str, model: str) -> dict:
        return match_quotas(model, self.catalog(region), self.quota_rows(region))

    def quota_history(self, region: str, code: str) -> dict:
        """Approved quota-increase requests for one quota code (Service Quotas keeps no other history). Read-only."""
        def get():
            self.calls["other"] += 1
            sq = self.client(region, "service-quotas")
            rows = []
            for p in sq.get_paginator("list_requested_service_quota_change_history_by_quota").paginate(ServiceCode="bedrock", QuotaCode=code):
                for r in p["RequestedQuotas"]:
                    rows.append({"status": r.get("Status"), "desired": r.get("DesiredValue"),
                                 "created": r["Created"].timestamp() if r.get("Created") else None,
                                 "last_updated": r["LastUpdated"].timestamp() if r.get("LastUpdated") else None})
            return {"available": True, "requests": rows}
        try:
            return self._call(self._cached, ("qhist", region, code), QUOTAS_TTL_S, get)
        except SourceError as exc:
            return {"available": False, "error": str(exc), "requests": []}

    # ------------------------------------------------------------------------------------------------ metrics
    def _gmd(self, region: str, queries: list[dict], start: int, end: int) -> tuple[dict[str, dict[int, float]], bool, list[str]]:
        """GetMetricData with pagination. Returns (label -> {ts: value}, complete, messages)."""
        cw = self.client(region, "cloudwatch")
        raw: dict[str, dict[int, float]] = {q["Label"]: {} for q in queries}
        complete, msgs = True, []
        kw = {"MetricDataQueries": queries, "StartTime": _dt(start), "EndTime": _dt(end), "ScanBy": "TimestampAscending"}
        while True:
            r = cw.get_metric_data(**kw)
            self.calls["get_metric_data"] += 1
            self.calls["metrics_requested"] += len(queries)
            for m in r.get("Messages") or []:
                msgs.append(f"{m.get('Code')}: {m.get('Value')}")
                complete = False
            for res in r["MetricDataResults"]:
                st = res.get("StatusCode", "Complete")
                if st in ("InternalError", "Forbidden"):
                    complete = False
                    msgs.append(f"{res.get('Label')}: {st}")
                for m in res.get("Messages") or []:
                    msgs.append(f"{res.get('Label')}: {m.get('Code')} {m.get('Value')}")
                d = raw.setdefault(res["Label"], {})
                for t, v in zip(res["Timestamps"], res["Values"]):
                    d[int(t.timestamp())] = float(v)
            if not r.get("NextToken"):
                # "PartialData" on the last page means CloudWatch could not return everything
                if any(res.get("StatusCode") == "PartialData" for res in r["MetricDataResults"]):
                    complete = False
                    msgs.append("PartialData without NextToken")
                return raw, complete, msgs
            kw["NextToken"] = r["NextToken"]

    def _fetch(self, region: str, model: str, start: int, end: int, period: int) -> tuple[dict, bool]:
        if end <= start:
            return {}, True
        qs = [{"Id": f"m{i}", "Label": name,
               "MetricStat": {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": name,
                                         "Dimensions": [{"Name": "ModelId", "Value": model}]},
                              "Period": period, "Stat": "Sum"}} for i, name in enumerate(METRICS)]
        raw, complete, msgs = self._gmd(region, qs, start, end)
        if msgs:
            self.last_error = {"utc": self.clock(), "kind": "partial", "error": "; ".join(msgs)[:300]}
        return raw, complete

    def _rows(self, region, model, start, end, period) -> list[Minute]:
        raw, complete = self._call(self._fetch, region, model, start, end, period)
        return build_minutes(model, region, raw, start, end, self.clock(), granularity_s=period, complete=complete)

    def _final_range(self, region: str, model: str, period: int, start: int, end: int, hint=None) -> list[Minute]:
        """Settled periods from the contiguous cache; fetches only what is missing. Incomplete periods are not cached.

        hint: the recent-window read (fetched_at, rs, re, rows). As time advances the final range grows by a minute
        that the recent read already returned; those rows are reused instead of querying CloudWatch again."""
        k = (region, model, period)
        with self._klock(("final",) + k):
            c = self._final.get(k)
            if c and hint and c["c0"] <= start <= c["c1"] < end and self.clock() - hint[0] < HINT_MAX_AGE_S \
                    and hint[1] <= c["c1"] and hint[2] >= end:
                fill = [m for m in hint[3] if c["c1"] <= m.ts < end]
                if len(fill) == (end - c["c1"]) // period and all(m.state in ("data", "zero") for m in fill):
                    c["rows"].update({m.ts: m for m in fill})
                    c["c1"] = end
            if c and start < c["c0"] <= end:                          # extend the cached range to the left only
                rows = self._rows(region, model, start, c["c0"], period)
                if any(m.state == "incomplete" for m in rows):
                    c = None                                          # do not stitch around a gap; refetch below
                else:
                    c["rows"].update({m.ts: m for m in rows})
                    c["c0"] = start
            if not c or not (c["c0"] <= start <= c["c1"]):
                c = {"c0": start, "c1": start, "rows": {}}
            if c["c1"] < end:
                rows = self._rows(region, model, c["c1"], end, period)
                for m in rows:
                    c["rows"][m.ts] = m                               # replaces any earlier version
                bad = [m.ts for m in rows if m.state == "incomplete"]
                c["c1"] = min(bad) if bad else end                    # re-request from the first incomplete period
            floor = self.clock() - CACHE_MAX_AGE_S
            if c["c0"] < floor:
                c["rows"] = {t: m for t, m in c["rows"].items() if t >= floor}
                c["c0"] = max(c["c0"], int(floor) - int(floor) % period)
            with self._lock:
                self._final[k] = c
            return [c["rows"][t] for t in range(start - start % period, end, period) if t in c["rows"]]

    def minutes(self, region: str, model: str, start: int, end: int) -> list[Minute]:
        """Records for [start, end): 300-s periods older than CloudWatch's 60-s retention, 60-s periods after."""
        now = self.clock()
        start, end = int(start), int(min(end, now + 60))
        edge = int(now - RETENTION_60S) // 300 * 300 + 600              # first ts with guaranteed 60-s data
        out: list[Minute] = []
        if start < edge:
            s5, e5 = start - start % 300, min(end, edge)
            out += self._final_range(region, model, 300, s5, e5)
            start = e5
        if start >= end:
            return out
        start -= start % 60
        fin_edge = int(now - FINAL_S) // 60 * 60
        fe = min(end, fin_edge)
        if start < fe:
            with self._lock:
                hint = self._recent.get((region, model))
            out += self._final_range(region, model, 60, start, fe, hint)
        rs = max(start, fin_edge)
        if rs < end:
            k = (region, model)
            with self._klock(("recent",) + k):
                hit = self._recent.get(k)
                if hit and now - hit[0] < RECENT_TTL_S and hit[1] <= rs:   # newer, uncovered minutes are pending anyway
                    rows = hit[3]
                else:
                    rows = self._rows(region, model, rs, end, 60)
                    with self._lock:
                        self._recent[k] = (now, rs, end, rows)
            out += [m for m in rows if rs <= m.ts < end]
        self._prune()
        dedup = {m.key(): m for m in out}                             # later (fresher) records win
        return [dedup[key] for key in sorted(dedup, key=lambda x: x[2])]

    def _prune(self) -> None:
        """Bound memory in long-running sessions: drop cached periods older than CACHE_MAX_AGE_S (at most once a minute)."""
        now = self.clock()
        if now - getattr(self, "_pruned_at", 0) < 60:
            return
        self._pruned_at = now
        floor = now - CACHE_MAX_AGE_S
        with self._lock:
            keys = list(self._final)
        for k in keys:
            with self._klock(("final",) + k):
                c = self._final.get(k)
                if not c:
                    continue
                if c["c1"] <= floor:
                    with self._lock:
                        self._final.pop(k, None)
                elif c["c0"] < floor:
                    c["rows"] = {t: m for t, m in c["rows"].items() if t >= floor}
                    c["c0"] = int(floor) - int(floor) % k[2] + k[2]

    def latest(self, region: str, model: str) -> dict:
        now = self.clock()
        rows = self.minutes(region, model, int(now - 86400), int(now))
        data = [m for m in rows if m.state == "data"]
        settled = [m for m in rows if m.state in ("data", "zero")]
        return {"latest_data": data[-1] if data else None, "current": settled[-1] if settled else None}

    def account_errors(self, region: str, start: int, end: int) -> dict:
        """Window totals of the error metrics WITHOUT dimensions. AWS: requests failing before the model is resolved
        are published without ModelId, so per-model error counts can undercount. 3 metrics, one period."""
        now = self.clock()
        old = start < now - RETENTION_60S
        unit = 300 if old else 60
        s = int(start) - int(start) % unit
        period = max(unit, -(-(int(end) - s) // unit) * unit)
        def get():
            qs = [{"Id": f"e{i}", "Label": n, "MetricStat": {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": n},
                                                              "Period": period, "Stat": "Sum"}} for i, n in enumerate(ERROR_METRICS)]
            raw, complete, msgs = self._gmd(region, qs, s, s + period)
            return {"throttles_429": sum(raw.get("InvocationThrottles", {}).values()),
                    "server_errors_5xx": sum(raw.get("InvocationServerErrors", {}).values()),
                    "client_errors_4xx": sum(raw.get("InvocationClientErrors", {}).values()),
                    "complete": complete, "start_ts": s, "end_ts": s + period}
        span_class = min((900, 3600, 86400, 604800, 2592000), key=lambda x: abs(x - (int(end) - int(start))))   # stable key
        return self._call(self._cached, ("acct_err", region, span_class), ACCOUNT_ERRORS_TTL_S, get)
