"""Live, read-only checks against the real research account (opt-in: OBS_LIVE=1, AWS profile research-admin).

Uses real CloudWatch records of the P3.1 campaign (Nova Micro, Dec 14-16 2026). No Bedrock inference.
"""

import os
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("OBS_LIVE") != "1", reason="live AWS test (set OBS_LIVE=1)")

from cloudwatch_reader import CloudWatchReader  # noqa: E402
from metrics import aggregate, burndown_rate, tpm_usage  # noqa: E402
from server import REGIONS, Api  # noqa: E402

MODEL = "us.amazon.nova-micro-v1:0"
P31_START = 1797354000          # Mon 2026-12-14 17:00Z: first P3.1 campaign block


@pytest.fixture(scope="module")
def api():
    r = CloudWatchReader(REGIONS, account="751605536513", profile=os.environ.get("AWS_PROFILE", "research-admin"))
    return Api(r)


def test_connectivity_and_identity(api):
    h = api.health({})
    assert h["ok"] and h["account"] == "751605536513" and ":root" not in h["identity_arn"]


def test_models_and_quotas(api):
    reg = [r for r in api.models({})["regions"] if r["region"] == "us-east-1"][0]
    assert MODEL in {m["model"] for m in reg["models"]}
    q = api.r.quotas("us-east-1", MODEL)
    assert q["tpm"]["value"] == 8e6 and q["rpm"]["value"] == 4000           # values verified for P3.1 on 2026-12-07


def test_real_records_computed_usage_matches_cloudwatch_estimate(api):
    ms = api.r.minutes("us-east-1", MODEL, P31_START, P31_START + 4 * 3600)
    data = [m for m in ms if m.state == "data"]
    assert len(data) > 50                                                    # 12 sessions of a few minutes each
    a = sum(tpm_usage(m, burndown_rate(MODEL)[0]) for m in data)
    b = sum(m.tpm_usage_cw for m in data if m.tpm_usage_cw)
    assert abs(a / b - 1) < 0.02                                              # formula vs EstimatedTPMQuotaUsage
    assert max(m.invocations for m in data) < 4000


@pytest.mark.parametrize("rk", ["15m", "1h", "1d", "1w", "1m"])
def test_all_ranges_on_real_data(api, rk):
    b = api.metrics({"model": MODEL, "region": "us-east-1", "range": rk})
    assert b["buckets"] and b["resolution_s"] == {"15m": 60, "1h": 60, "1d": 300, "1w": 1800, "1m": 3600}[rk]
    for x in b["buckets"]:
        if x["state"] in ("data", "zero"):
            assert x["tpm_min"] <= x["tpm_avg"] <= x["tpm_max"] + 1e-6


def test_aggregation_of_real_campaign_hour_preserves_peaks(api):
    ms = api.r.minutes("us-east-1", MODEL, P31_START, P31_START + 3600)
    minute_peak = max(tpm_usage(m, 1) for m in ms if m.state != "pending")
    hour = aggregate(ms, 3600, 1, {}, P31_START, P31_START + 3600)[0]
    assert hour["tpm_max"] == pytest.approx(minute_peak)                      # peak not averaged away
    assert hour["tpm_avg"] < hour["tpm_max"]


def test_incremental_poll_is_cheap(api):
    now = time.time()
    api.r.minutes("us-east-1", MODEL, int(now - 3600), int(now))
    n = api.r.calls["get_metric_data"]
    api.r.minutes("us-east-1", MODEL, int(now - 3600), int(now) + 1)
    assert api.r.calls["get_metric_data"] - n <= 1
