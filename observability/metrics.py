"""Pure metric logic: burndown rates, quota matching, minute records, TPM/RPM usage and historical aggregation.

No AWS calls here; everything is unit-tested offline.

Definitions (per model and source region, one-minute records):
    RPM            = Invocations in the minute
    TPMQuotaUsage  = InputTokenCount + CacheWriteInputTokenCount + OutputTokenCount * BurndownRate
    TPMUtilization = TPMQuotaUsage / applied TPM quota        RPMUtilization = RPM / applied RPM quota

This is quota *consumption* after the request finished. It is not the reservation Bedrock holds while a request is in
flight (input + max_tokens), and it is not the configured limit (the applied quota), which is shown as its own line.

Missing vs zero: CloudWatch publishes no datapoint for a minute without invocations. A minute older than
`settle_s` without any datapoint is recorded as state "zero" (no traffic); a newer one is "pending" (CloudWatch may
still publish it) and carries no values. Late corrections replace a minute wholesale (dedupe key: model, region, ts).
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field

# CloudWatch AWS/Bedrock metric -> record field
METRICS = {
    "Invocations": "invocations",
    "InputTokenCount": "input_tokens",
    "CacheWriteInputTokenCount": "cache_write_tokens",
    "OutputTokenCount": "output_tokens",
    "EstimatedTPMQuotaUsage": "tpm_usage_cw",
    "InvocationThrottles": "throttles_429",
    "InvocationServerErrors": "server_errors_5xx",
    "InvocationClientErrors": "client_errors_4xx",
}
RANGES = {"15m": (900, 60), "1h": (3600, 60), "1d": (86400, 300), "1w": (7 * 86400, 1800), "1m": (30 * 86400, 3600)}
SETTLE_S = 300          # newer minutes without a datapoint are "pending", not zero
FINAL_S = 900           # minutes older than this are cached as final (later revisions are still refetched in the lookback)


# ----------------------------------------------------------------------------------------------------- burndown
def burndown_rate(model_id: str) -> tuple[float, str]:
    """Output-token burndown rate for the TPM quota (AWS Bedrock quota documentation).

    Anthropic Claude 3.7 Sonnet and later Claude models: 5 (each output token counts 5x against TPM).
    Every other model: 1.
    """
    m = model_id.lower()
    if "anthropic.claude" not in m:
        return 1.0, "1x (non-Anthropic model)"
    if re.search(r"claude-3-7|claude-(sonnet|opus|haiku)-[4-9]|claude-[4-9]", m):
        return 5.0, "5x (Anthropic Claude 3.7 or later)"
    return 1.0, "1x (Anthropic Claude before 3.7)"


# ----------------------------------------------------------------------------------------------------- quotas
def quota_scope(model_id: str) -> str:
    p = model_id.split(".", 1)[0]
    if p == "global":
        return "Global cross-region"
    if p in ("us", "eu", "apac", "jp", "au", "ca", "us-gov"):
        return "Cross-region"
    return "On-demand"


def base_model_id(model_id: str) -> str:
    p = model_id.split(".", 1)
    return p[1] if p[0] in ("global", "us", "eu", "apac", "jp", "au", "ca", "us-gov") and len(p) == 2 else model_id


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def match_quotas(model_id: str, catalog: dict[str, dict], quotas: list[dict]) -> dict:
    """Applied TPM/RPM quotas for a model id, matched by exact quota name.

    catalog: base model id -> {"providerName", "modelName"} (bedrock:ListFoundationModels)
    quotas:  service-quotas rows {"QuotaCode", "QuotaName", "Value"}
    Names: "<scope> model inference tokens|requests per minute for <Provider> <Model name>[ V1]". Variants for long
    context, latency-optimized or custom deployments are excluded. No match -> None (utilization is then n/a).
    """
    info = catalog.get(base_model_id(model_id))
    scope = quota_scope(model_id)
    out = {"scope": scope, "tpm": None, "rpm": None, "matched_on": None}
    if not info:
        out["matched_on"] = "model not in the Bedrock catalog"
        return out
    names = [f"{info['providerName']} {info['modelName']}", info["modelName"]]
    for kind, key in (("tokens", "tpm"), ("requests", "rpm")):
        want = {_norm(f"{scope} model inference {kind} per minute for {n}{v}") for n in names for v in ("", " V1")}
        hits = [q for q in quotas if _norm(q["QuotaName"]) in want]
        if hits:
            q = sorted(hits, key=lambda q: q["QuotaName"])[0]
            out[key] = {"value": q["Value"], "code": q["QuotaCode"], "name": q["QuotaName"]}
    out["matched_on"] = names[0]
    return out


# ----------------------------------------------------------------------------------------------------- records
@dataclass
class Minute:
    ts: int                       # start of the period, epoch seconds UTC
    model: str
    region: str
    granularity_s: int = 60       # 60, or 300 for data older than 15 days (CloudWatch retention)
    state: str = "pending"        # data | zero | pending
    invocations: float | None = None
    input_tokens: float | None = None
    cache_write_tokens: float | None = None
    output_tokens: float | None = None
    tpm_usage_cw: float | None = None
    throttles_429: float | None = None
    server_errors_5xx: float | None = None
    client_errors_4xx: float | None = None
    reported: list[str] = field(default_factory=list)   # metrics that had a datapoint

    def key(self) -> tuple[str, str, int]:
        return (self.model, self.region, self.ts)


def build_minutes(model: str, region: str, raw: dict[str, dict[int, float]], start: int, end: int, now: float,
                  granularity_s: int = 60, settle_s: int = SETTLE_S) -> list[Minute]:
    """One record per period in [start, end). raw: CloudWatch metric name -> {period start ts: value}."""
    g = granularity_s
    out = []
    t = start - start % g
    while t < end:
        rec = Minute(ts=t, model=model, region=region, granularity_s=g)
        got = {m: raw.get(m, {}).get(t) for m in METRICS}
        if any(v is not None for v in got.values()):
            rec.state = "data"
            rec.reported = sorted(m for m, v in got.items() if v is not None)
            for m, f in METRICS.items():
                setattr(rec, f, got[m] if got[m] is not None else (None if m == "EstimatedTPMQuotaUsage" else 0.0))
        elif now - (t + g) >= settle_s:
            rec.state = "zero"
            for m, f in METRICS.items():
                setattr(rec, f, None if m == "EstimatedTPMQuotaUsage" else 0.0)
        out.append(rec)
        t += g
    return out


def tpm_usage(rec: Minute, burndown: float) -> float | None:
    """Quota consumption of one period (tokens). None when the period is pending."""
    if rec.state == "pending":
        return None
    return (rec.input_tokens or 0.0) + (rec.cache_write_tokens or 0.0) + (rec.output_tokens or 0.0) * burndown


def per_minute(value: float | None, granularity_s: int) -> float | None:
    return None if value is None else value / (granularity_s / 60)


def utilization(value: float | None, quota: float | None) -> float | None:
    if value is None or not quota:
        return None
    return value / quota


# ----------------------------------------------------------------------------------------------------- aggregation
def _stats(xs: list[float]) -> tuple[float | None, float | None, float | None]:
    if not xs:
        return None, None, None
    return sum(xs) / len(xs), max(xs), min(xs)


def aggregate(minutes: list[Minute], resolution_s: int, burndown: float, quotas: dict, start: int, end: int) -> list[dict]:
    """Buckets of `resolution_s`. TPM/RPM keep average, maximum and minimum of the per-minute rates (never a sum of
    minute TPMs); token composition is the average per minute; error counts are summed. Pending minutes are excluded
    from every statistic; a bucket with only pending minutes has state "pending" and null values."""
    qt = (quotas.get("tpm") or {}).get("value")
    qr = (quotas.get("rpm") or {}).get("value")
    buckets: dict[int, list[Minute]] = {}
    for m in minutes:
        if start <= m.ts < end:
            buckets.setdefault(m.ts - m.ts % resolution_s, []).append(m)
    out = []
    b = start - start % resolution_s
    while b < end:
        ms = [m for m in buckets.get(b, []) if m.state != "pending"]
        n_pending = len(buckets.get(b, [])) - len(ms)
        row = {"ts": b, "resolution_s": resolution_s, "n_data": sum(m.state == "data" for m in ms),
               "n_zero": sum(m.state == "zero" for m in ms), "n_pending": n_pending,
               "granularity_s": max((m.granularity_s for m in ms), default=60)}
        if not ms:
            row["state"] = "pending" if n_pending or b + resolution_s > end - SETTLE_S else "missing"
            out.append(row)
            b += resolution_s
            continue
        row["state"] = "data" if row["n_data"] else "zero"
        # per-period rates, normalised to per minute (a 300-s period's rate is its 5-minute average)
        tpm = [per_minute(tpm_usage(m, burndown), m.granularity_s) for m in ms]
        rpm = [per_minute(m.invocations, m.granularity_s) for m in ms]
        minutes_covered = sum(m.granularity_s for m in ms) / 60
        row["tpm_avg"], row["tpm_max"], row["tpm_min"] = _stats(tpm)
        row["rpm_avg"], row["rpm_max"], row["rpm_min"] = _stats(rpm)
        # an average over periods of different length must be weighted by time: use totals / minutes covered
        row["tpm_avg"] = sum(tpm_usage(m, burndown) for m in ms) / minutes_covered
        row["rpm_avg"] = sum(m.invocations or 0 for m in ms) / minutes_covered
        for f in ("input_tokens", "cache_write_tokens", "output_tokens"):
            row[f"{f}_pm"] = sum(getattr(m, f) or 0 for m in ms) / minutes_covered
        row["output_burndown_pm"] = row["output_tokens_pm"] * burndown
        cw = [m.tpm_usage_cw for m in ms if m.tpm_usage_cw is not None]
        row["tpm_usage_cw_avg"] = sum(cw) / minutes_covered if cw else None
        row["tpm_util_avg"], row["tpm_util_max"] = utilization(row["tpm_avg"], qt), utilization(row["tpm_max"], qt)
        row["rpm_util_avg"], row["rpm_util_max"] = utilization(row["rpm_avg"], qr), utilization(row["rpm_max"], qr)
        for f in ("throttles_429", "server_errors_5xx", "client_errors_4xx"):
            row[f] = sum(getattr(m, f) or 0 for m in ms)
        row["cache_write_reported"] = any("CacheWriteInputTokenCount" in m.reported for m in ms)
        out.append(row)
        b += resolution_s
    return out


def minute_dict(m: Minute, burndown: float, quotas: dict) -> dict:
    d = asdict(m)
    u = tpm_usage(m, burndown)
    d["tpm_usage"] = per_minute(u, m.granularity_s)
    d["rpm"] = per_minute(m.invocations, m.granularity_s)
    d["tpm_util"] = utilization(d["tpm_usage"], (quotas.get("tpm") or {}).get("value"))
    d["rpm_util"] = utilization(d["rpm"], (quotas.get("rpm") or {}).get("value"))
    return d


def resolution_for(range_key: str) -> int:
    return RANGES[range_key][1]


def finite(x):
    """JSON-safe number (no NaN/inf)."""
    return x if isinstance(x, (int, float)) and math.isfinite(x) else None
