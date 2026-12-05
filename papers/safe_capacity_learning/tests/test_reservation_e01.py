"""E0.1: quota verification, calibration plans, timing sweep (offline)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from slc.reservation import calibration, quota_check
from slc.reservation.probe import SWEEP, ProbeDesign, pairwise_discriminability, sweep_budget, sweep_pattern
from slc.reservation.prompts import build_long_prompt, estimate_tokens
from slc.reservation.runner import load_config

CFG = load_config()


def _reading(region, t, tpm, rpm, cross=150e6, err=None):
    return {"region": region, "read_at": t.isoformat(), "quotas": {
        "cris_tpm": {"applied": tpm, "error_reason": err, "default": 8e6},
        "cris_rpm": {"applied": rpm, "default": 4000.0},
        "model_tokens_per_day": {"applied": 5.76e9, "default": 5.76e9},
        "cross_model_tokens_per_day": {"applied": cross, "default": 7e8}}}


T0 = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)


def test_zero_applied_quota_is_not_verified() -> None:
    rs = [_reading("us-east-2", T0, 8e6, 400), _reading("us-east-2", T0 + timedelta(hours=1), 0.0, 0.0)]
    a = quota_check.assess(rs, "us-east-2")
    assert not a["verified"]
    assert any("applied value is 0.0" in r for r in a["reasons"])
    assert any("changed" in r for r in a["reasons"])


def test_defaults_never_substitute_for_applied() -> None:
    a = quota_check.assess([_reading("us-east-2", T0, 0.0, 0.0)], "us-east-2")
    assert a["latest_applied"]["cris_tpm"] == 0.0
    assert a["defaults_for_reference_only"]["cris_tpm"] == 8e6 and not a["verified"]


def test_stable_nonzero_readings_verify() -> None:
    rs = [_reading("us-east-1", T0, 8e6, 4000), _reading("us-east-1", T0 + timedelta(minutes=45), 8e6, 4000)]
    assert quota_check.assess(rs, "us-east-1")["verified"]


def test_readings_too_close_or_with_error_reason_fail() -> None:
    close = [_reading("us-east-1", T0, 8e6, 4000), _reading("us-east-1", T0 + timedelta(minutes=5), 8e6, 4000)]
    assert not quota_check.assess(close, "us-east-1")["verified"]
    err = [_reading("us-east-1", T0, 8e6, 4000), _reading("us-east-1", T0 + timedelta(hours=1), 8e6, 4000, err={"ErrorCode": "X"})]
    assert not quota_check.assess(err, "us-east-1")["verified"]


def test_read_quotas_uses_only_read_only_calls() -> None:
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"Quota": {"Value": 1.0, "Adjustable": False}}), stderr="")

    r = quota_check.read_quotas("us-east-2", profile="ro", runner=run)
    assert all(c[3] == "service-quotas" and c[4] in ("get-service-quota", "get-aws-default-service-quota") for c in calls)
    assert all("--profile" in c for c in calls)
    assert set(r["quotas"]) == set(quota_check.QUOTA_CODES)


def test_billable_stages_refuse_without_verified_quotas(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(quota_check, "RECORD", tmp_path / "none.jsonl")
    with pytest.raises(SystemExit, match="not verified"):
        quota_check.require_verified_quotas("us-east-2")


# -- calibration plans ---------------------------------------------------------
def test_smoke_plan_is_32_requests_over_four_treatments() -> None:
    plan = calibration.smoke_plan(CFG)
    assert len(plan) == 32
    assert {p["max_tokens"] for p in plan} == {128, 512, 1024, 4096}
    c = calibration.cost_estimate(plan)
    assert c["billable_requests"] == 32 and c["cost_usd"] < 0.01


def test_calibration_plan_long_inputs_and_validation_probe() -> None:
    plan = calibration.calibration_plan()
    billable = [p for p in plan if "expect" not in p]
    assert len(billable) == 5 and all(p["target_input_tokens"] == 20_000 for p in billable)
    assert {p["max_tokens"] for p in billable} == {128, 1024, 4096, 10000}
    assert any(p["max_tokens"] == 10001 and "ValidationException" in p["expect"] for p in plan)
    assert calibration.cost_estimate(plan)["cost_usd"] < 0.01


def test_long_prompt_near_20k_and_same_instruction() -> None:
    for i in range(5):
        p = build_long_prompt(i)
        assert 18_000 <= estimate_tokens(p) <= 21_000
        assert "exactly 8 numbered points" in p


def test_validate_smoke_flags_output_gap_and_truncation() -> None:
    ev = []
    for t, out, stop in (("E1-A", 128, "max_tokens"), ("E1-D", 100, "end_turn")):
        for k in range(8):
            ev.append({"treatment": t, "scheduled_t": 0.0, "success": True, "throttled": False, "ttft_ms": 400.0,
                       "e2e_ms": 900.0, "input_tokens": 510, "output_tokens": out, "stop_reason": stop,
                       "nominal_reservation": 510 + (128 if t == "E1-A" else 4096), "estimated_consumption": 510 + out,
                       "dispatch_lag_ms": 0.0, "retry_count": 0})
    v = calibration.validate_smoke(ev, CFG)
    assert v["by_treatment"]["E1-A"]["truncation_rate"] == 1.0
    assert not v["validity"]["valid"]


# -- timing sweep --------------------------------------------------------------
D400 = ProbeDesign(q_tpm=8e6, q_rpm=400, input_tokens=21000, n_conditioner=260, n_probe=40)


def test_sweep_has_required_delays() -> None:
    assert SWEEP == ("during", 0.0, 1.0, 5.0, 15.0, 30.0, 60.0)


def test_sweep_signatures_fast_dispatch() -> None:
    pat = sweep_pattern(D400, seeds=1, latency_s=2.0, dispatch_spread_s=0.5)
    assert all(abs(v) < 0.05 for v in pat["H0"].values())
    assert pat["H1"]["during"] > 0.5 and all(abs(pat["H1"][k]) < 0.05 for k in ("0.0", "5.0", "60.0"))
    assert pat["H2_bucket"]["0.0"] > 0.2 and abs(pat["H2_bucket"]["30.0"]) < 0.05
    assert pat["H2_window"]["30.0"] > 0.5 and abs(pat["H2_window"]["60.0"]) < 0.05
    disc = pairwise_discriminability(pat)
    assert all(v["detectable"] for v in disc.values())


def test_slow_dispatch_hides_h1() -> None:
    """Confounder: if the burst takes longer to dispatch than a request lasts,
    early conditioners are refunded before the probe, and H1 vanishes."""
    pat = sweep_pattern(D400, seeds=1, latency_s=2.0, dispatch_spread_s=3.0)
    assert abs(pat["H1"]["during"]) < 0.05
    assert not pairwise_discriminability(pat)["H0 vs H1"]["detectable"]


def test_sweep_budget_counts_separate_trials() -> None:
    b = sweep_budget(D400, reps=5, daily_tokens=150e6)
    assert b["trials"] == 70
    assert b["trials_per_day_within_budget"] * b["tokens_per_trial"] <= 75e6
    assert b["days_needed"] >= 6
