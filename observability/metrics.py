"""Pure metric logic: burndown rates, quota matching, minute records, TPM/RPM usage and historical aggregation.

No AWS calls here; everything is unit-tested offline. Definitions and sources: docs/METRIC_DEFINITIONS.md.

Per model and source region, one-minute records:
    RPM            = Invocations in the minute
    TPMQuotaUsage  = InputTokenCount + CacheWriteInputTokenCount + OutputTokenCount * BurndownRate
    TPMUtilization = TPMQuotaUsage / applied TPM quota        RPMUtilization = RPM / applied RPM quota

This is quota *consumption* at the end of each request (AWS: "InputTokenCount + CacheWriteInputTokenCount +
(OutputTokenCount x burndown rate)"). Throttling is decided on the *reservation* (input + max_tokens at request start),
which CloudWatch does not publish; utilization below 100% therefore does not guarantee the absence of throttles.
It is quota utilization only - not GPU, serving-capacity or model utilization.

States of a period: "data" (a datapoint exists), "zero" (no datapoint, older than SETTLE_S, complete response:
Bedrock publishes nothing for minutes without invocations), "pending" (no datapoint yet, newer than SETTLE_S), and
"incomplete" (CloudWatch returned a partial/failed result for the request, so absence is not evidence of zero).
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field

# CloudWatch AWS/Bedrock metric -> record field (names per the Bedrock runtime-metrics documentation)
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
ERROR_METRICS = ("InvocationThrottles", "InvocationServerErrors", "InvocationClientErrors")
RANGES = {"15m": (900, 60), "1h": (3600, 60), "1d": (86400, 300), "1w": (7 * 86400, 1800), "1m": (30 * 86400, 3600)}
SETTLE_S = 300          # newer minutes without a datapoint are "pending", not zero
FINAL_S = 900           # minutes older than this are cached as final (later revisions are still refetched in the lookback)
NO_VALUE_STATES = ("pending", "incomplete")


# ----------------------------------------------------------------------------------------------------- burndown
# Output-token burndown rates. AWS: "The burndown rate for output tokens varies by Anthropic Claude model. Each
# Anthropic model card lists the burndown rate"; "OpenAI GPT-5.6 Sol, GPT-5.6 Terra, and GPT-5.6 Luna ... 10x";
# "Unless otherwise specified in the model card, the burndown rate for all other models is 1:1".
# Claude rates below are only those confirmed by AWS documentation or AWS blog posts (see METRIC_DEFINITIONS.md).
# A Claude model not listed has an UNKNOWN rate (None): the dashboard then uses CloudWatch EstimatedTPMQuotaUsage
# and reports the rate implied by it, instead of guessing.
BURNDOWN_TABLE: list[tuple[str, float, str]] = [
    (r"openai\.gpt-5-6-(sol|terra|luna)|gpt-5\.6-(sol|terra|luna)", 10.0, "10x (AWS quota docs: GPT-5.6 Sol/Terra/Luna)"),
    (r"anthropic\.claude-3-7-sonnet", 5.0, "5x (AWS quota docs: Claude 3.7 Sonnet)"),
    (r"anthropic\.claude-(sonnet|opus)-4-(?!\d)|anthropic\.claude-(sonnet|opus)-4-20", 5.0, "5x (AWS quota docs: Claude Sonnet 4 / Opus 4)"),
    (r"anthropic\.claude-opus-4-1", 5.0, "5x (AWS docs/blog: Claude Opus 4.1)"),
    (r"anthropic\.claude-(sonnet|opus)-4-[56]", 5.0, "5x (AWS blog: Claude Sonnet/Opus 4.5 and 4.6)"),
    (r"anthropic\.claude-haiku-4-5", 5.0, "5x (AWS blog: Claude Haiku 4.5)"),
    (r"anthropic\.claude-(3-haiku|3-sonnet|3-opus|3-5-sonnet|3-5-haiku|instant|v2)", 1.0, "1x (AWS quota docs: pre-3.7 Claude, 1:1)"),
]


def burndown_rate(model_id: str) -> tuple[float | None, str]:
    """(rate, source). rate None = not documented for this model: use CloudWatch EstimatedTPMQuotaUsage."""
    m = model_id.lower()
    for pat, rate, why in BURNDOWN_TABLE:
        if re.search(pat, m):
            return rate, why
    if "anthropic.claude" in m or "openai.gpt-5" in m:
        return None, "unknown: rate is on the model card; using CloudWatch EstimatedTPMQuotaUsage"
    return 1.0, "1x (AWS default 1:1 unless the model card says otherwise)"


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
    state: str = "pending"        # data | zero | pending | incomplete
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
                  granularity_s: int = 60, settle_s: int = SETTLE_S, complete: bool = True) -> list[Minute]:
    """One record per period in [start, end). raw: CloudWatch metric name -> {period start ts: value}.

    complete=False (CloudWatch reported PartialData/InternalError for some query): periods without a datapoint are
    "incomplete" instead of "zero" - absence is only evidence of zero traffic when the response was complete."""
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
        elif not complete:
            rec.state = "incomplete"
        elif now - (t + g) >= settle_s:
            rec.state = "zero"
            for m, f in METRICS.items():
                setattr(rec, f, None if m == "EstimatedTPMQuotaUsage" else 0.0)
        out.append(rec)
        t += g
    return out


def tpm_usage(rec: Minute, burndown: float | None) -> float | None:
    """Quota consumption of one period (tokens). None when the period has no values.

    burndown None (undocumented for the model): CloudWatch EstimatedTPMQuotaUsage, or None if it was not published."""
    if rec.state in NO_VALUE_STATES:
        return None
    if burndown is None:
        return 0.0 if rec.state == "zero" else rec.tpm_usage_cw
    return (rec.input_tokens or 0.0) + (rec.cache_write_tokens or 0.0) + (rec.output_tokens or 0.0) * burndown


def per_minute(value: float | None, granularity_s: int) -> float | None:
    return None if value is None else value / (granularity_s / 60)


def utilization(value: float | None, quota: float | None) -> float | None:
    if value is None or not quota:
        return None
    return value / quota


def implied_burndown(minutes: list[Minute]) -> float | None:
    """Output burndown implied by AWS's own EstimatedTPMQuotaUsage: (est - input - cache_write) / output."""
    ms = [m for m in minutes if m.state == "data" and m.tpm_usage_cw is not None and (m.output_tokens or 0) > 0]
    out = sum(m.output_tokens for m in ms)
    if not ms or out <= 0:
        return None
    return (sum(m.tpm_usage_cw for m in ms) - sum((m.input_tokens or 0) + (m.cache_write_tokens or 0) for m in ms)) / out


# ----------------------------------------------------------------------------------------------------- aggregation
def _stats(xs: list[float]) -> tuple[float | None, float | None, float | None]:
    xs = [x for x in xs if x is not None]
    if not xs:
        return None, None, None
    return sum(xs) / len(xs), max(xs), min(xs)


def _bucket(ms: list[Minute], burndown: float | None, qt: float | None, qr: float | None) -> dict:
    """Statistics of settled periods (data/zero). Rates are per minute; a 300-s period's rate is its 5-min average."""
    row: dict = {}
    tpm = [per_minute(tpm_usage(m, burndown), m.granularity_s) for m in ms]
    rpm = [per_minute(m.invocations, m.granularity_s) for m in ms]
    minutes_covered = sum(m.granularity_s for m in ms) / 60
    _, row["tpm_max"], row["tpm_min"] = _stats(tpm)
    _, row["rpm_max"], row["rpm_min"] = _stats(rpm)
    # time-weighted averages (totals / minutes covered), never a sum of minute TPMs
    usage = [tpm_usage(m, burndown) for m in ms]
    known = [(u, m) for u, m in zip(usage, ms) if u is not None]
    row["tpm_avg"] = sum(u for u, _ in known) / (sum(m.granularity_s for _, m in known) / 60) if known else None
    row["rpm_avg"] = sum(m.invocations or 0 for m in ms) / minutes_covered
    for f in ("input_tokens", "cache_write_tokens", "output_tokens"):
        row[f"{f}_pm"] = sum(getattr(m, f) or 0 for m in ms) / minutes_covered
    row["output_burndown_pm"] = None if burndown is None else row["output_tokens_pm"] * burndown
    cw = [m.tpm_usage_cw for m in ms if m.tpm_usage_cw is not None]
    row["tpm_usage_cw_avg"] = sum(cw) / minutes_covered if cw else None
    row["tpm_util_avg"], row["tpm_util_max"] = utilization(row["tpm_avg"], qt), utilization(row["tpm_max"], qt)
    row["rpm_util_avg"], row["rpm_util_max"] = utilization(row["rpm_avg"], qr), utilization(row["rpm_max"], qr)
    for f in ("throttles_429", "server_errors_5xx", "client_errors_4xx"):
        row[f] = sum(getattr(m, f) or 0 for m in ms)
    row["cache_write_reported"] = any("CacheWriteInputTokenCount" in m.reported for m in ms)
    return row


def _counts(ms_all: list[Minute]) -> dict:
    return {f"n_{st}": sum(m.state == st for m in ms_all) for st in ("data", "zero", "pending", "incomplete")}


def aggregate(minutes: list[Minute], resolution_s: int, burndown: float | None, quotas: dict, start: int, end: int) -> list[dict]:
    """Buckets of `resolution_s`. TPM/RPM keep average, maximum and minimum of the per-minute rates (never a sum of
    minute TPMs); token composition is the average per minute; error counts are summed. Pending and incomplete
    periods are excluded from every statistic. A bucket with no settled period is "pending", "incomplete" or
    "missing" with null values; a bucket with settled and incomplete periods is flagged `partial`."""
    qt = (quotas.get("tpm") or {}).get("value")
    qr = (quotas.get("rpm") or {}).get("value")
    buckets: dict[int, list[Minute]] = {}
    for m in minutes:
        if start <= m.ts < end:
            buckets.setdefault(m.ts - m.ts % resolution_s, []).append(m)
    out = []
    b = start - start % resolution_s
    while b < end:
        allm = buckets.get(b, [])
        ms = [m for m in allm if m.state not in NO_VALUE_STATES]
        row = {"ts": b, "resolution_s": resolution_s, **_counts(allm),
               "granularity_s": max((m.granularity_s for m in ms), default=60)}
        if not ms:
            row["state"] = ("incomplete" if row["n_incomplete"] else
                            "pending" if row["n_pending"] or b + resolution_s > end - SETTLE_S else "missing")
        else:
            row["state"] = "data" if row["n_data"] else "zero"
            row["partial"] = bool(row["n_incomplete"])
            row.update(_bucket(ms, burndown, qt, qr))
        out.append(row)
        b += resolution_s
    return out


def summary(minutes: list[Minute], burndown: float | None, quotas: dict, start: int, end: int) -> dict:
    """Whole-window figures for the summary cards (computed here, not in the browser)."""
    qt = (quotas.get("tpm") or {}).get("value")
    qr = (quotas.get("rpm") or {}).get("value")
    allm = [m for m in minutes if start <= m.ts < end]
    ms = [m for m in allm if m.state not in NO_VALUE_STATES]
    out = {"start_ts": start, "end_ts": end, **_counts(allm)}
    if ms:
        out.update(_bucket(ms, burndown, qt, qr))
    out["implied_burndown"] = implied_burndown(allm)
    out["tpm_source"] = "formula" if burndown is not None else "cloudwatch_estimate"
    return out


def minute_dict(m: Minute, burndown: float | None, quotas: dict) -> dict:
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
