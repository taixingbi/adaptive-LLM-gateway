"""Phase 2 (realistic workloads): arrival processes, plans, gates, summaries and pre-registered analyses."""

from __future__ import annotations

import json

import numpy as np
import pytest

from slc.capacity import realistic as R
from slc.capacity import realistic_analysis as A
from slc.capacity.runner import Blocked

CAMP = R.campaign()
CAL = {"operating_rps": 16, "burst_size": 24}


def test_config_scope_and_phase1_not_resumable():
    assert CAMP["campaign"] == "capacity-phase-2"
    assert set(CAMP["approval"]["scope"]) == {"C", "D", "E", "F"}
    assert "E1R" not in CAMP["approval"]["scope"] and "E2P" not in CAMP["approval"]["scope"]
    assert CAMP["expected_role"] == "slc-capacity-ec2-client" and CAMP["identity"] is None


def test_require_blocks_without_approval():
    bad = {**CAMP, "approval": {**CAMP["approval"], "approved": False}}
    with pytest.raises(Blocked):
        R.require(bad, "E")
    with pytest.raises(Blocked):
        R.require(CAMP, "E1R")


@pytest.mark.parametrize("shape,extra", [
    ("steady", {}), ("poisson", {}), ("bursts", {"burst_size": 24, "burst_every_s": 15, "burst_span_s": 0.5}),
    ("sinusoid", {"amplitude": 0.75, "period_s": 60}), ("mixed", {"p_long": 0.2}),
    ("token_bursts", {"long_every_s": 15, "long_span_s": 3}),
])
def test_shapes_match_mean_rate(shape, extra):
    spec = {"shape": shape, "rate": 8, "duration_s": 3600, "max_tokens": 1024, "long_max_tokens": 1024, "seed": 3, **extra}
    rows = R.schedule(spec)
    assert abs(len(rows) / 3600 - 8) < 0.25
    t = [r["t"] for r in rows]
    assert t == sorted(t) and t[0] >= 0 and t[-1] < 3600
    assert R.schedule(spec) == rows                       # deterministic


def test_bursts_cluster_and_long_shares():
    b = R.schedule({"shape": "bursts", "rate": 8, "duration_s": 600, "burst_size": 24, "burst_every_s": 15,
                    "burst_span_s": 0.5, "max_tokens": 1024, "seed": 1})
    t = np.array([r["t"] for r in b])
    in_burst = ((t - 7.5) % 15 < 0.5).mean()
    assert in_burst > 0.18                                # 24 of 120 per period land in 0.5 s
    w4 = R.schedule({"shape": "mixed", "rate": 8, "duration_s": 3600, "p_long": 0.2, "max_tokens": 1024,
                     "long_max_tokens": 1024, "seed": 2})
    w6 = R.schedule({"shape": "token_bursts", "rate": 8, "duration_s": 3600, "long_every_s": 15, "long_span_s": 3,
                     "max_tokens": 1024, "long_max_tokens": 1024, "seed": 2})
    s4 = np.mean([r["kind"] == "long" for r in w4])
    s6 = np.mean([r["kind"] == "long" for r in w6])
    assert abs(s4 - 0.2) < 0.02 and abs(s6 - 0.2) < 0.01


def test_segments_rates_and_max_tokens():
    rows = R.schedule({"shape": "segments", "duration_s": 900, "seed": 5,
                       "segments": [[15, 0, 1024], [15, 12, 10000]]})
    t = np.array([r["t"] for r in rows])
    mt = np.array([r["max_tokens"] for r in rows])
    assert not ((t % 30) < 15).any()                      # rate 0 segments are empty
    assert set(mt) == {10000}
    assert abs(len(rows) / 900 - 6) < 0.6


def test_prompts():
    from slc.reservation.prompts import estimate_tokens

    assert R.short_prompt(0) == R.short_prompt(16)
    # estimate_tokens is ~4 chars/token: ~1.33x Bedrock's count (512 estimated = 384 measured in phase 1)
    assert 450 < estimate_tokens(R.short_prompt(3)) < 600
    assert 2000 < estimate_tokens(R.long_prompt(3)) < 2900


def test_plan_C_ladder_and_E_pairing():
    c = R.plan(CAMP, "C")
    assert [w["level"] for w in c] == [1, 2, 4, 8, 12, 16]
    e = R.plan(CAMP, "E", CAL)
    assert len(e) == 24
    for b in range(1, 9):
        ws = [w for w in e if w["block"] == b]
        assert sorted(w["arm"] for w in ws) == ["R1", "R2", "R3"]
        sch = [R.schedule(w["clients"][0]) for w in ws]
        strip = [[(r["t"], r["prompt_index"], r["kind"]) for r in s] for s in sch]
        assert strip[0] == strip[1] == strip[2]          # identical offered schedule within a block
        assert {s[0]["max_tokens"] for s in sch} == {128, 4096, 10000}
    orders = {tuple(w["arm"] for w in e if w["block"] == b) for b in range(1, 9)}
    assert len(orders) > 1                                # randomized order


def test_plan_F_foreground_independent_and_ramp():
    f = R.plan(CAMP, "F", CAL)
    assert len(f) == 32
    assert [w["condition"] for w in f if w["rep"] == 1] == ["B0", "B1", "B2", "B3"]
    for rep in range(1, 9):
        ws = [w for w in f if w["rep"] == rep]
        a = [R.schedule(w["clients"][0]) for w in ws]
        assert all(x == a[0] for x in a)                  # same A schedule in every condition
        for w in ws:
            assert w["clients"][0]["role"] == "A"
            assert not any(k.startswith("B") or k in ("segments",) for k in w["clients"][0] if k not in ("block",))
    low = R.plan(CAMP, "F", {"operating_rps": 10, "burst_size": 10})
    b2 = [w for w in low if w["condition"] == "B2"][0]["clients"][1]
    assert b2["rate"] == pytest.approx(6.0)               # aggregate kept at the operating level


def test_plan_D_shapes():
    d = R.plan(CAMP, "D", CAL)
    assert len(d) == 12
    assert sorted({w["shape_id"] for w in d}) == ["W1", "W2", "W3", "W4", "W5", "W6"]
    for w in d:
        assert w["clients"][0]["rate"] == 8


def test_estimates_fit_caps():
    tot = sum(R.stage_estimate(CAMP, s, CAL if s in "DEF" else None)["tokens"] for s in ("S", "C", "D", "E", "F"))
    co = CAMP["carryover"]
    assert tot < 45e6
    assert tot + co["input_tokens"] + co["output_tokens"] < CAMP["proposed_caps"]["tokens_total"]


def _ev(k, *, ttft=400.0, code=None, status=200, kind="short", start=0.0):
    ok = code is None
    return {"seq": k, "kind": kind, "start_ts": start, "end_ts": start + 1.2, "dispatch_lateness_s": 0.001,
            "ttft_ms": ttft if ok else None, "e2e_ms": 1200.0 if ok else 50.0, "success": ok,
            "input_tokens": 384 if ok else None, "output_tokens": 101 if ok else None, "stop_reason": "end_turn" if ok else None,
            "error_code": code, "http_status": status if code else 200, "error_message": "Service capacity limit" if code else None,
            "nominal_reservation": 10384, "estimated_consumption": 485 if ok else None}


def test_window_summary_and_gates():
    evs = [_ev(k, start=k * 0.1) for k in range(90)] + [_ev(90, code="ServiceUnavailableException", status=503),
                                                       _ev(91, code="EndpointConnectionError", status=None)]
    meta = {"spec": {"duration_s": 10}, "n_scheduled": 92, "n_dispatched": 92, "new_connections": 5}
    s = A.window_summary(evs, [{"in_flight": 3, "cpu_cores": 0.4, "rss_mb": 80, "fds": 30, "tcp443": 5}], meta,
                         slo=CAMP["slo"])
    assert s["n_capacity_503"] == 1 and s["n_transport"] == 1 and s["n_ok"] == 90
    assert s["slo_share"] == pytest.approx(90 / 92)
    assert s["achieved_rps"] == pytest.approx(9.2)
    assert R.gate(s, CAMP["gates"]) == ["transport errors"]
    assert R.provider_ok(s, CAMP["gates"]) == ["503 share"]
    s2 = {**s, "transport_share": 0.0, "any_503_share": 0.0}
    assert R.gate(s2, CAMP["gates"]) == [] and R.provider_ok(s2, CAMP["gates"]) == []


def test_slo_long_vs_short():
    assert A.slo_met({"success": True, "kind": "long", "ttft_ms": 1500, "e2e_ms": 9000}, CAMP["slo"])
    assert not A.slo_met({"success": True, "kind": "short", "ttft_ms": 1500, "e2e_ms": 2000}, CAMP["slo"])


def _summ(ttft, err=0.0, transport=0.0):
    return {"n_scheduled": 1440, "n_dispatched": 1440, "transport_share": transport, "lateness_ms": {"p99": 2.0},
            "ttft_ms": {"p50": ttft, "p95": ttft * 2, "p99": ttft * 3}, "e2e_ms": {"p50": 1200, "p95": 2000},
            "provider_error_share": err, "any_503_share": err, "throttle_share": 0.0, "success_rps": 16, "slo_goodput_rps": 15,
            "output_tokens": {"mean": 101}, "nominal_reservation_outstanding_mean": 1e5,
            "consumption_outstanding_mean": 1e4, "max_tokens_stop_share": 0.0, "n_503": 0, "n_429": 0}


def test_e_analyze_detects_shift_and_equivalence():
    rng = np.random.default_rng(0)
    ws = []
    for b in range(1, 9):
        base = 400 + rng.normal(0, 10)
        for arm, d in (("R1", 0), ("R2", 1), ("R3", 60)):
            ws.append({"window_id": f"E-b{b:02d}-{arm}", "block": b, "arm": arm, "summary": _summ(base + d + rng.normal(0, 3))})
    r = A.e_analyze(ws)
    assert r["blocks_valid"] == list(range(1, 9))
    assert r["reading"]["ttft_p50_R3_minus_R1_ms"] == "difference (Holm-adjusted)"
    assert r["reading"]["errors_R3_minus_R1"] == "equivalent within the pre-registered margin"
    ws[0]["summary"] = _summ(400, transport=0.05)            # invalid window drops its whole block
    assert 1 not in A.e_analyze(ws)["blocks_valid"]


def test_f_analyze_no_interference():
    ws = []
    rng = np.random.default_rng(1)
    for rep in range(1, 9):
        for c in ("B0", "B1", "B2", "B3"):
            ws.append({"window_id": f"F-r{rep}-{c}", "rep": rep, "condition": c, "role": "A",
                       "summary": _summ(400 + rng.normal(0, 2))})
            if c != "B0":
                ws.append({"window_id": f"F-r{rep}-{c}", "rep": rep, "condition": c, "role": "B",
                           "summary": {**_summ(420), "offered_rps": 12}})
    r = A.f_analyze(ws)
    assert r["reps_valid"] == list(range(1, 9))
    assert r["reading"]["A_ttft_p50_B2_minus_B0_ms"] == "no interference within the pre-registered margin"


def test_holm():
    h = A.holm({"a": 0.01, "b": 0.04})
    assert h["a"]["reject"] and h["b"]["reject"]
    h = A.holm({"a": 0.03, "b": 0.04})
    assert not h["a"]["reject"] and not h["b"]["reject"]
    h = A.holm({"a": 0.01, "b": 0.06})
    assert h["a"]["reject"] and not h["b"]["reject"]


def test_ledger_carryover(tmp_path):
    camp = {**CAMP, "campaign": "t"}
    led = R.CampaignLedger(camp, tmp_path / "ledger.json")
    assert led.tokens() == 0
    import slc.capacity.realistic as mod

    orig = mod.ROOT
    try:
        mod.ROOT = tmp_path
        led = mod.ledger(camp)
        assert led.state["totals"]["requests"] == 68082
        assert led.tokens() == 11601408 + 3084682
        assert led.check(requests=300000, tokens=0, cost=0, day="2026-12-06") == ["requests cap"]
    finally:
        mod.ROOT = orig


def test_calibration_rule(tmp_path):
    import slc.capacity.realistic as mod

    camp = {**CAMP, "campaign": "t"}
    d = tmp_path / "t" / "C"
    d.mkdir(parents=True)
    gates = [{"window_id": f"C-{lv}rps", "level": lv, "failed": [] if lv <= 12 else ["dispatch lateness"]} for lv in (1, 2, 4, 8, 12, 16)]
    (d / "gates.jsonl").write_text("\n".join(json.dumps(g) for g in gates) + "\n")
    (d / "windows.jsonl").write_text("\n".join(json.dumps({"window_id": g["window_id"], "summary": {
        "e2e_ms": {"p95": 1500.0}, "in_flight_mean": 18.0}}) for g in gates) + "\n")
    orig = mod.ROOT
    try:
        mod.ROOT = tmp_path
        cal = mod.write_calibration(camp)
    finally:
        mod.ROOT = orig
    assert cal["operating_rps"] == 12 and cal["burst_size"] == 18
