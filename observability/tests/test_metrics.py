"""Pure metric logic: burndown, TPM/RPM usage and utilization, quota matching, zero vs pending, aggregation."""

import pytest

from fakes import CLAUDE, MODEL, FakeBedrock, FakeQuotas
from metrics import RANGES, Minute, aggregate, build_minutes, burndown_rate, match_quotas, minute_dict, tpm_usage

T = 1797800400  # synthetic, hour-aligned


def rec(ts, inv=10, inp=1000, cw=0, out=200, state="data", g=60, **kw):
    return Minute(ts=ts, model=MODEL, region="us-east-1", granularity_s=g, state=state, invocations=inv, input_tokens=inp,
                  cache_write_tokens=cw, output_tokens=out, throttles_429=kw.get("thr", 0), server_errors_5xx=kw.get("se", 0),
                  client_errors_4xx=kw.get("ce", 0))


@pytest.mark.parametrize("model,rate", [
    ("us.amazon.nova-micro-v1:0", 1), ("meta.llama3-70b-instruct-v1:0", 1),
    ("us.anthropic.claude-3-5-sonnet-20241022-v2:0", 1), ("anthropic.claude-3-haiku-20240307-v1:0", 1),
    ("us.anthropic.claude-3-7-sonnet-20250219-v1:0", 5), ("us.anthropic.claude-sonnet-4-6", 5),
    ("us.anthropic.claude-opus-4-1-20250805-v1:0", 5), ("us.anthropic.claude-haiku-4-5-20251001-v1:0", 5),
    ("global.anthropic.claude-sonnet-4-5-20250929-v1:0", 5)])
def test_burndown_rates(model, rate):
    assert burndown_rate(model)[0] == rate


def test_tpm_usage_formula_with_cache_write_and_burndown():
    r = rec(T, inp=1000, cw=300, out=200)
    assert tpm_usage(r, 1) == 1500
    assert tpm_usage(r, 5) == 1000 + 300 + 200 * 5


def test_utilization_uses_applied_quotas():
    q = {"tpm": {"value": 10000.0}, "rpm": {"value": 100.0}}
    d = minute_dict(rec(T, inv=25, inp=1000, cw=0, out=500), 5, q)
    assert d["tpm_usage"] == 3500 and d["tpm_util"] == pytest.approx(0.35)
    assert d["rpm"] == 25 and d["rpm_util"] == pytest.approx(0.25)
    assert minute_dict(rec(T), 1, {"tpm": None, "rpm": None})["tpm_util"] is None


def test_quota_matching_by_scope_and_exact_name():
    cat = {m["modelId"]: m for m in FakeBedrock().list_foundation_models()["modelSummaries"]}
    q = match_quotas(MODEL, cat, FakeQuotas.ROWS)
    assert q["scope"] == "Cross-region" and q["tpm"]["value"] == 8e6 and q["rpm"]["value"] == 4000
    od = match_quotas("amazon.nova-micro-v1:0", cat, FakeQuotas.ROWS)
    assert od["scope"] == "On-demand" and od["tpm"]["code"] == "L-CFA4FA0D" and od["rpm"] is None
    c = match_quotas(CLAUDE, cat, FakeQuotas.ROWS)
    assert c["tpm"]["code"] == "L-15B8E632"                      # not the 1M-context variant
    assert match_quotas("us.vendor.unknown-v1", cat, FakeQuotas.ROWS)["tpm"] is None


def test_zero_vs_pending_vs_data():
    now = T + 3600
    raw = {"Invocations": {T: 5.0}, "InputTokenCount": {T: 50.0}, "OutputTokenCount": {T: 10.0}}
    ms = build_minutes(MODEL, "us-east-1", raw, T, now, now)
    assert ms[0].state == "data" and ms[0].cache_write_tokens == 0.0 and ms[0].tpm_usage_cw is None
    assert "CacheWriteInputTokenCount" not in ms[0].reported
    assert ms[1].state == "zero" and ms[1].invocations == 0.0
    assert ms[-1].state == "pending" and ms[-1].invocations is None   # within the settle window
    assert tpm_usage(ms[-1], 1) is None and tpm_usage(ms[1], 1) == 0.0


def test_aggregation_never_sums_minute_tpm():
    ms = [rec(T + i * 60, inv=10, inp=900, out=100) for i in range(5)]   # 1,000 TPM every minute
    b = aggregate(ms, 300, 1, {}, T, T + 300)[0]
    assert b["tpm_avg"] == 1000 and b["tpm_max"] == 1000 and b["tpm_min"] == 1000   # not 5,000
    assert b["rpm_avg"] == 10


def test_aggregation_keeps_avg_max_min_and_sums_errors():
    ms = [rec(T + i * 60, inv=i + 1, inp=100 * (i + 1), out=0, thr=1, se=i % 2, ce=2) for i in range(30)]
    q = {"tpm": {"value": 10000.0}, "rpm": {"value": 100.0}}
    b = aggregate(ms, 1800, 1, q, T, T + 1800)[0]
    assert b["tpm_max"] == 3000 and b["tpm_min"] == 100 and b["tpm_avg"] == pytest.approx(1550)
    assert b["rpm_max"] == 30 and b["rpm_min"] == 1 and b["rpm_avg"] == pytest.approx(15.5)
    assert b["throttles_429"] == 30 and b["server_errors_5xx"] == 15 and b["client_errors_4xx"] == 60
    assert b["tpm_util_avg"] == pytest.approx(0.155) and b["tpm_util_max"] == pytest.approx(0.3)
    assert b["rpm_util_max"] == pytest.approx(0.3)


def test_aggregation_excludes_pending_and_counts_zero_minutes():
    ms = [rec(T, inv=10, inp=600, out=0), rec(T + 60, inv=0, inp=0, out=0, state="zero"),
          Minute(ts=T + 120, model=MODEL, region="us-east-1")]                     # pending
    b = aggregate(ms, 300, 1, {}, T, T + 300)[0]
    assert b["n_data"] == 1 and b["n_zero"] == 1 and b["n_pending"] == 1
    assert b["tpm_avg"] == 300 and b["tpm_min"] == 0                              # (600 + 0) / 2 settled minutes
    only_pending = aggregate([Minute(ts=T, model=MODEL, region="us-east-1")], 60, 1, {}, T, T + 60)[0]
    assert only_pending["state"] == "pending" and "tpm_avg" not in only_pending


def test_burndown_adjusted_token_composition():
    b = aggregate([rec(T, inp=1000, cw=100, out=200)], 60, 5, {}, T, T + 60)[0]
    assert b["input_tokens_pm"] == 1000 and b["cache_write_tokens_pm"] == 100 and b["output_tokens_pm"] == 200
    assert b["output_burndown_pm"] == 1000 and b["tpm_avg"] == 2100


def test_five_minute_source_periods_are_normalised_per_minute():
    m5 = rec(T, inv=50, inp=5000, out=0, g=300)                                   # 5-min sums
    b = aggregate([m5], 3600, 1, {}, T, T + 3600)[0]
    assert b["tpm_avg"] == 1000 and b["tpm_max"] == 1000 and b["rpm_avg"] == 10 and b["granularity_s"] == 300


@pytest.mark.parametrize("key", list(RANGES))
def test_all_five_ranges_bucket_counts(key):
    span, res = RANGES[key]
    ms = [rec(T + i * 60) for i in range(min(span // 60, 120))]
    out = aggregate(ms, res, 1, {}, T, T + span)
    assert len(out) == span // res
    assert all(b["ts"] % res == 0 for b in out)
    assert {"15m": 60, "1h": 60, "1d": 300, "1w": 1800, "1m": 3600}[key] == res
