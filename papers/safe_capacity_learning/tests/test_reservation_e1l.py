"""E1-L probe design, H0/H1/H2 discrimination, controls (offline)."""

from __future__ import annotations

import pytest

from slc.reservation.client import RateLimiter, classify_throttle, quota_aware_concurrency
from slc.reservation.probe import DELTAS, HYPOTHESES, ProbeDesign, predicted_pattern, separation, simulate_trial, trial_budget
from slc.reservation.quota import h_pressure, littles_law_check, quantities

D400 = ProbeDesign(q_tpm=8e6, q_rpm=400, input_tokens=21000, n_conditioner=260, n_probe=40)


def test_three_quantities_are_distinct() -> None:
    q = quantities(rpm=300, reservation=4596, consumption=600, latency_s=2.0)
    assert q["cumulative_reserved_per_min"] == 300 * 4596
    assert q["consumed_per_min"] == 300 * 600
    assert q["in_flight_requests"] == pytest.approx(10)
    assert q["outstanding_reserved_gross"] == pytest.approx(10 * 4596)
    assert q["outstanding_reserved_beyond_consumption"] == pytest.approx(10 * 3996)
    assert len({round(v) for k, v in q.items() if k != "in_flight_requests"}) == 4


def test_hypothesis_pressures_ordered() -> None:
    kw = dict(rpm=300, reservation=4596, consumption=600, latency_s=2.0)
    h0, h1, h2 = (h_pressure(hypothesis=h, **kw) for h in ("H0", "H1", "H2"))
    assert h0 == 300 * 600 and h0 < h1 < h2
    with pytest.raises(ValueError):
        h_pressure(hypothesis="H9", **kw)


def _steady_events(rate=5.0, dur=2.0, n=400):
    return [{"start_ts": i / rate, "end_ts": i / rate + dur} for i in range(n)]


def test_littles_law_holds_in_steady_state() -> None:
    r = littles_law_check(_steady_events(), planned_latency_s=1.5)
    assert r["ok"] and r["ratio_observed_to_predicted"] == pytest.approx(1.0, abs=0.05)
    assert r["littles_law_in_flight"] == pytest.approx(10.0, rel=0.05)
    assert r["planned_to_observed_latency"] == pytest.approx(0.75, rel=0.01)


def test_littles_law_flags_too_few() -> None:
    assert not littles_law_check(_steady_events(n=3))["ok"]


def test_probe_design_satisfies_constraints() -> None:
    c = D400.checks()
    assert all(c.values()), c
    hi, lo = D400.per_trial(D400.m_hi), D400.per_trial(D400.m_lo)
    assert hi["consumed"] == lo["consumed"]  # matched actual consumption
    assert hi["cumulative_reserved"] > 8e6 > lo["cumulative_reserved"]
    assert D400.n_conditioner + D400.n_probe <= 320


@pytest.mark.parametrize("h", HYPOTHESES)
def test_simulated_patterns_match_hypothesis_signatures(h) -> None:
    pat = predicted_pattern(D400, seeds=2, latency_s=2.0)[h]
    if h == "H0":
        assert all(abs(pat[d]) < 0.05 for d in DELTAS)
    if h == "H1":
        assert pat["concurrent"] > 0.5 and abs(pat["after"]) < 0.05 and abs(pat["next"]) < 0.05
    if h == "H2_bucket":
        assert pat["concurrent"] > 0.5 and pat["after"] > 0.2 and abs(pat["next"]) < 0.05
    if h == "H2_window":
        assert pat["concurrent"] > 0.5 and pat["after"] > 0.5 and abs(pat["next"]) < 0.05


def test_separation_collapses_for_slow_requests() -> None:
    """Honest limit: with long request durations, refill hides H2_bucket from H1."""
    fast = separation(predicted_pattern(D400, seeds=2, latency_s=2.0))
    slow = separation(predicted_pattern(D400, seeds=2, latency_s=6.0))
    assert fast > 0.3 and slow < fast


def test_control_arm_never_throttles_probe() -> None:
    for h in HYPOTHESES:
        for d in DELTAS:
            assert simulate_trial(D400, m=D400.m_lo, delta=d, hypothesis=h, seed=1)["probe_throttle"] == 0.0


def test_trial_budget_respects_daily_cap() -> None:
    b = trial_budget(D400, reps=5, daily_tokens=150e6)
    assert b["trials"] == 30
    assert b["trials_per_day_within_budget"] * b["tokens_per_trial"] <= 0.5 * 150e6
    assert b["days_needed"] == 3
    assert 5 < b["cost_usd"] < 10


def test_infeasible_when_quota_zero() -> None:
    from slc.reservation.probe import solve_by_simulation

    assert solve_by_simulation(q_tpm=0, q_rpm=0, daily_tokens=150e6) is None


# -- controls ---------------------------------------------------------------
@pytest.mark.parametrize("code,msg,cause", [
    ("ThrottlingException", "Too many tokens per day, please wait before trying again.", "daily_quota"),
    ("ThrottlingException", "Too many tokens, please wait before trying again.", "tpm"),
    ("ThrottlingException", "Too many requests, please wait before trying again.", "rpm"),
    ("ThrottlingException", "Rate exceeded", "unknown"),
    ("ThrottlingException", None, "unknown"),
    ("ServiceUnavailableException", "Bedrock is unable to process your request.", "service_unavailable"),
    ("ValidationException", "bad input", None),
])
def test_throttle_cause_never_guessed(code, msg, cause) -> None:
    assert classify_throttle(code, msg) == cause


def test_rate_limiter_caps_arrivals_independent_of_concurrency() -> None:
    clock = {"t": 0.0}
    waits = []

    def sleep(s):
        waits.append(s)
        clock["t"] += s

    lim = RateLimiter(120, clock=lambda: clock["t"], sleep=sleep)  # 2 per second
    starts = []
    for _ in range(10):  # 10 eager workers asking at once
        lim.acquire()
        starts.append(clock["t"])
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g == pytest.approx(0.5) for g in gaps)


def test_quota_aware_concurrency_uses_latency_and_caps_rate() -> None:
    rows = quota_aware_concurrency(rpm_quota=400, latency_s=1.5, rpm_fractions=[0.25, 0.8])
    assert [r["concurrency"] for r in rows] == [3, 8]
    assert [r["rate_cap_rpm"] for r in rows] == [100, 320]
    # c / L can exceed the cap if latency drops: hence the limiter.
    assert rows[1]["expected_rpm_unlimited"] >= rows[1]["rate_cap_rpm"]
