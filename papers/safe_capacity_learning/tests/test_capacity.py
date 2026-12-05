"""Capacity-error phase: statistics, designs, budget, analyses, gate, leakage and P0 regression tests.

No AWS calls. P0 regression tests read the git-ignored window-2 raw data and skip if it is absent.
"""

from __future__ import annotations

import copy
import json

import numpy as np
import pytest

from slc.capacity import analysis, budget, designs, evidence, predict, runner, stats, synth
from slc.reservation.client import _headers

E1R_SCHEDULE_SHA256 = "6cfeb63dc0cd3f94d923d90f043f9c1854c1c45b946fc838a041d3c5b92a8a2e"  # docs/E1R_PREREGISTRATION.md


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------
def test_sign_tests():
    assert stats.sign_test(14, 0) == pytest.approx(2 / 2**14)
    assert stats.sign_test(0, 0) is None
    assert stats.sign_flip_test([1, 2, 3, 4, 5]) == pytest.approx(2 / 32)
    assert stats.sign_flip_test([0.0] * 6) == 1.0
    p_mc = stats.sign_flip_test([0.01] * 25, n_resamples=20_000, seed=1)
    assert p_mc < 0.001


def test_cluster_bootstrap_rr_not_estimable_without_control_events():
    r = stats.cluster_bootstrap([(5, 100, 0, 100), (0, 100, 0, 100), (3, 100, 0, 100)], n_boot=500)
    assert r["relative_risk"] is None and "not estimable" in r["rr_note"]
    assert r["risk_difference"] == pytest.approx(8 / 300)
    r2 = stats.cluster_bootstrap([(5, 100, 1, 100), (4, 100, 2, 100)], n_boot=500)
    assert r2["relative_risk"] == pytest.approx(3.0)


def test_spearman_dispersion_power():
    assert stats.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert stats.dispersion_index([0, 0, 50, 0], [100] * 4) > 10
    draw = stats.zero_inflated_draw(1.0, 0.0, [0.02])
    assert stats.power_paired(draw, 8, n_sim=50, n_perm=200) == 1.0


# ---------------------------------------------------------------------------
# evidence manifest
# ---------------------------------------------------------------------------
def test_evidence_manifest_detects_changes(tmp_path):
    root = tmp_path / "raw"
    root.mkdir()
    (root / "a.jsonl").write_text('{"x": 1}\n')
    (root / "b.json").write_text("{}")
    man = tmp_path / "m.json"
    assert evidence.main(["write", "--root", str(root), "--out", str(man)]) == 0
    assert evidence.main(["write", "--root", str(root), "--out", str(man)]) == 1  # never overwrite
    assert evidence.main(["verify", "--root", str(root), "--manifest", str(man)]) == 0
    (root / "a.jsonl").write_text('{"x": 2}\n')
    (root / "c.jsonl").write_text("")
    d = evidence.diff(json.loads(man.read_text()), root)
    assert d == {"missing": [], "added": ["c.jsonl"], "changed": ["a.jsonl"]}


@pytest.mark.skipif(not evidence.WINDOW2_MANIFEST.exists() or not evidence.WINDOW2_ROOT.exists(), reason="raw data absent")
def test_window2_raw_data_unchanged():
    d = evidence.diff(json.loads(evidence.WINDOW2_MANIFEST.read_text()), evidence.WINDOW2_ROOT)
    assert d["missing"] == [] and d["changed"] == [], d


# ---------------------------------------------------------------------------
# P0 audit regression (window-2 exploratory numbers must not drift)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def p0(tmp_path_factory):
    if not (evidence.WINDOW2_ROOT / "E1L_formal_mp" / "requests.jsonl").exists():
        pytest.skip("window-2 raw data absent")
    from slc.capacity import audit

    return audit.run(out=tmp_path_factory.mktemp("p0") / "audit.json")


def test_p0_counts(p0):
    assert p0["provenance"]["n"] == 336
    assert p0["provenance"]["http_status"] == {"503": 336}
    assert p0["provenance"]["had_first_token"] == 0 and p0["provenance"]["aws_request_id_recorded"] == 0
    assert sum(v["n_503"] for v in p0["census"].values()) == 336
    assert all("conditioner|M_hi|10000" in v["by_role_arm_max_tokens"] or v["n_503"] == 0 for v in p0["census"].values())
    assert p0["concentration"]["m_lo_trials_with_any_503"] == 0
    assert p0["concentration"]["m_hi_trials_with_any_503"] == 14
    sep = p0["client_error_separation"]
    assert sep["client_errors_with_http_status"] == 0 and sep["503_records_that_are_client_errors"] == 0


def test_p0_denominators(p0):
    v0 = p0["denominators"]["V0_reported: conditioners, ladder+formal, all pairs"]
    assert v0["n"] == 39 and v0["n_pairs_hi_gt_lo"] == 14 and v0["n_pairs_lo_gt_hi"] == 0
    assert v0["mean"] == pytest.approx(0.0056867, abs=1e-6)
    v3 = p0["denominators"]["V3: formal only, excluded pair removed"]
    assert v3["n"] == 34 and v3["n_pairs_hi_gt_lo"] == 11 and v3["sign_test_p"] == pytest.approx(2 / 2**11)


# ---------------------------------------------------------------------------
# designs and budget
# ---------------------------------------------------------------------------
def test_e1r_schedule_frozen_and_balanced():
    rows = designs.e1r_schedule()
    assert designs.schedule_hash(rows) == E1R_SCHEDULE_SHA256
    blocks = {}
    for r in rows:
        blocks.setdefault(r["block"], []).append(r["arm"])
    assert len(blocks) == 33 and all(sorted(v) == ["R1", "R2", "R3"] for v in blocks.values())
    assert sum(1 for b in blocks if b <= 30) == 30
    assert {r["session"] for r in rows if r["block"] <= 15} == {1} and {r["session"] for r in rows if 16 <= r["block"] <= 30} == {2}
    assert all(r["n_treatment"] == 1521 and r["n_sentinel"] == 100 for r in rows)
    orders = {tuple(v) for v in blocks.values()}
    assert len(orders) > 1  # randomized, not a fixed order


def test_e1r_replacements_do_not_change_earlier_blocks():
    cfg = designs.load("capacity_e1r.yaml")
    cfg2 = copy.deepcopy(cfg)
    cfg2["blocks"]["max_replacements"] = 0
    a = [r for r in designs.e1r_schedule(cfg) if not r["replacement"]]
    b = designs.e1r_schedule(cfg2)
    assert a == b


def test_e1d_iso_cells_and_e1s_feasibility():
    for c in designs.e1d_cells():
        if c.get("kind") == "iso":
            assert abs(c["nominal"] - c["iso_target"]) / c["iso_target"] < 0.02
            assert 128 <= c["max_tokens"] <= designs.MAX_TOKENS_LIMIT
    feas = designs.e1s_feasibility()
    assert max(r["outstanding_nominal_x_tpm"] for r in feas) < 1.0       # 1.5-2x outstanding is infeasible
    assert max(r["per_minute_nominal_x_tpm"] for r in feas) > 1.5        # per-minute reservation flow is not
    assert all(r["rpm"] <= 3000 for r in feas)


def test_budget_estimates():
    camp = designs.load("capacity_campaign.yaml")
    e = budget.e1r(camp)
    assert e.units == 90 and e.tokens == pytest.approx(90 * 1621 * 485, rel=1e-9)
    assert e.peak_requests_per_minute < camp["applied_quotas"]["rpm"]
    chk = budget.campaign_check(camp, [e, budget.e2_pilot(camp)])
    assert chk["ok"], chk
    bad = budget.campaign_check(camp, [e, budget.e2_pilot(camp)], used_today_tokens=100e6)
    assert not bad["checks"]["session_fits_cross_model_quota_with_headroom"]


# ---------------------------------------------------------------------------
# analyses (synthetic inputs)
# ---------------------------------------------------------------------------
def test_classify():
    base = {"success": False, "error_message": "Service capacity limit has been reached. Please try again later."}
    assert analysis.classify({**base, "error_code": "ServiceUnavailableException", "http_status": 503}) == "capacity_503"
    assert analysis.classify({**base, "error_code": "ServiceUnavailableException", "http_status": 503, "error_message": "x"}) == "other_503"
    assert analysis.classify({"error_code": "ThrottlingException", "http_status": 429}) == "throttle_429"
    assert analysis.classify({"error_code": "EndpointConnectionError", "http_status": None}) == "transport"
    assert analysis.classify({"error_code": "ModelErrorException", "http_status": 424}) == "other_prov"
    assert analysis.classify({"error_code": None, "success": True}) == "ok"


def test_e1r_analysis_detects_and_rejects():
    cfg = designs.load("capacity_e1r.yaml")
    t, e = synth.e1r(seed=1)
    r = analysis.e1r_analyze(t, e, cfg)
    assert r["n_valid_blocks"] == 30 and r["primary"]["decision"] == "replicated: R3 > R1"
    assert r["primary"]["pooled"]["relative_risk"] is None
    t0, e0 = synth.e1r(seed=2, p_any={"R1": 0.0, "R2": 0.0, "R3": 0.0})
    assert analysis.e1r_analyze(t0, e0, cfg)["primary"]["decision"] == "not replicated"


def test_e1r_validity_is_outcome_blind_and_uses_replacements():
    cfg = designs.load("capacity_e1r.yaml")
    t, e = synth.e1r(n_blocks=31, seed=3)
    for x in e:  # block 2: transport failures in one arm -> whole block invalid
        if x["block"] == 2 and x["arm"] == "R1" and x["role"] == "treatment" and x["seq"] < 10:
            x.update(error_code="EndpointConnectionError", http_status=None, success=False, ttft_ms=None)
    r = analysis.e1r_analyze(t, e, cfg)
    assert 2 in r["invalid_blocks"] and 2 not in r["valid_blocks"] and 31 in r["valid_blocks"]
    assert r["n_valid_blocks"] == 30
    assert runner.replacements_needed(t, e, cfg) == 1


def test_e2_and_e1d_and_e1s_analyses():
    w, a, b = synth.e2(a_ttft_shift={"B3": 400.0})
    r = analysis.e2_analyze(w, a, b)
    assert r["descriptive_reading"] == "request-level only"
    assert r["feasibility"]["A_events_with_background_fields"] == 0 and r["feasibility"]["windows_with_any_429"] == []
    assert r["paired_vs_B0"]["B3_minus_B0_A_ttft_p50_ms"]["mean"] > 200
    assert analysis.e1d_analyze(synth.e1d_rows(model="nominal_total"))["best_cv"] == "nominal_total"
    assert analysis.e1d_analyze(synth.e1d_rows(model="max_tokens"))["best_cv"] == "max_tokens"
    s = analysis.e1s_run_summary(synth.e1s_events(p_during=0.05), pressure_start=3e6, pressure_end=3e6 + 60)
    assert s["n_capacity_503"] > 0 and s["last_503_after_pressure_end_s"] is None
    assert analysis.page_trend_test([[0, 1, 2]] * 8, n_perm=2000)["p_one_sided"] < 0.01


def test_figures_render_synthetic(tmp_path):
    from slc.capacity import figures

    cfg = designs.load("capacity_e1r.yaml")
    t, e = synth.e1r(seed=1)
    res = analysis.e1r_analyze(t, e, cfg)
    rows = synth.e1d_rows()
    for x in rows:
        x["ttft_p50_ms"] = 600.0
    w, a, b = synth.e2()
    paths = [figures.e1r_paired(res, out=tmp_path, synthetic=True), figures.e1r_ttft(res, out=tmp_path, synthetic=True),
             *figures.e1d_all(rows, out=tmp_path, synthetic=True),
             figures.e1s_timeline({"S_hi": analysis.e1s_run_summary(synth.e1s_events(), pressure_start=3e6, pressure_end=3e6 + 60)},
                                  60, out=tmp_path, synthetic=True),
             figures.e2_foreground(analysis.e2_analyze(w, a, b), out=tmp_path, synthetic=True)]
    assert len(paths) == 10 and all(p.exists() and p.stat().st_size > 5000 for p in paths)


# ---------------------------------------------------------------------------
# execution gate and safety rules
# ---------------------------------------------------------------------------
def test_gate_blocks_without_approval():
    camp = designs.load("capacity_campaign.yaml")
    assert camp["approval"]["approved"] is False  # the committed config is NOT approved
    with pytest.raises(runner.Blocked):
        runner.require_approval(camp, "E1R")
    ok = copy.deepcopy(camp)
    ok["approval"].update(approved=True, approved_by="someone", approved_utc="2026-12-06T00:00:00Z")
    runner.require_approval(ok, "E1R")
    with pytest.raises(runner.Blocked):
        runner.require_approval(ok, "E1D")  # not in scope


def test_campaign_ledger_caps(tmp_path):
    camp = designs.load("capacity_campaign.yaml")
    led = runner.CampaignLedger(camp, tmp_path / "l.json")
    assert led.check(requests=10, tokens=1000, cost=0.01, day="2026-12-06") == []
    assert "per-UTC-day token cap" in led.check(requests=10, tokens=61_000_000, cost=0.01, day="d")
    assert "cross-model daily quota headroom" in led.check(requests=10, tokens=30_000_000, cost=0.01, day="d",
                                                           other_usage_today=95_000_000)
    led.record("E1R", [{"input_tokens": 384, "output_tokens": 100}] * 10, day="d")
    assert led.state["totals"]["requests"] == 10 and led.day_tokens("d") == 4840
    assert runner.CampaignLedger(camp, tmp_path / "l.json").tokens() == 4840


def test_safety_rules():
    s = designs.load("capacity_campaign.yaml")["safety"]
    assert runner.safety_action({"capacity_503_share": 0.01}, [], s) == "continue"
    assert runner.safety_action({"capacity_503_share": 0.2}, ["continue"], s) == "pause"
    assert runner.safety_action({"capacity_503_share": 0.2}, ["pause"], s) == "stop"
    assert runner.safety_action({"throttle_share": 0.1}, [], s) == "stop"
    assert runner.hard_stop([{"daily_quota_exhausted": True}]) == "daily token quota exhausted"
    assert runner.hard_stop([{"error_code": "AccessDeniedException"}]).startswith("credentials")
    assert runner.hard_stop([{"error_code": "ServiceUnavailableException"}]) is None


def test_next_fire_alignment():
    t = runner.next_fire(None, min_gap_s=90, now=1_000_000.0)
    assert t % 60 == 1 and int(t // 60) % 2 == 0 and t - 1_000_000.0 >= 40
    t2 = runner.next_fire(t + 10, min_gap_s=90, now=t + 10)
    assert t2 - (t + 10) >= 90 and t2 % 60 == 1


def test_response_headers_kept_without_secrets():
    md = {"HTTPHeaders": {"x-amzn-requestid": "r1", "x-amzn-errortype": "ServiceUnavailableException:", "date": "d",
                          "content-type": "application/json"}}
    assert _headers(md) == {"x-amzn-requestid": "r1", "x-amzn-errortype": "ServiceUnavailableException:"}


# ---------------------------------------------------------------------------
# E3: no leakage of future information
# ---------------------------------------------------------------------------
def _ev(start, dur, *, ok=True, ttft=0.5, m=128):
    e = {"start_ts": start, "end_ts": start + dur, "ttft_ms": ttft * 1000 if ok else None, "success": ok,
         "error_code": None if ok else "ServiceUnavailableException", "http_status": 200 if ok else 503,
         "error_message": None if ok else "Service capacity limit has been reached.", "nominal_reservation": 384 + m,
         "max_tokens": m}
    return e


def test_e3_features_are_causal():
    own = [_ev(t, 1.0) for t in np.arange(0, 20, 0.5)]
    tau = 10.0
    f = predict.o1_features(own, tau)
    future = own + [_ev(10.2, 0.1, ok=False), _ev(9.9, 5.0, ok=False)]  # 503 returned after tau
    assert predict.o1_features(future, tau)["o1_recent_503"] == f["o1_recent_503"] == 0
    assert predict.o1_features(future, tau)["o1_outstanding"] == f["o1_outstanding"] + 1  # in flight, outcome unknown
    cw = [{"label": "InvocationServerErrors", "period_start_ts": 0.0, "period_s": 60, "value": 7.0}]
    assert predict.o2_features(cw, 60 + predict.CW_DELAY_S - 0.1)["o2_server_errors"] == 0.0
    assert predict.o2_features(cw, 60 + predict.CW_DELAY_S + 0.1)["o2_server_errors"] == 7.0
    bg = [_ev(9.0, 3.0, m=10000)]
    assert predict.o3_features(bg, tau)["o3_bg_max_tokens_k"] == 10.0
    assert predict.o3_features(bg, 8.0)["o3_bg_outstanding"] == 0.0


def test_e3_evaluate_chronological():
    runs = {}
    for i in range(5):
        ev = synth.e1s_events(seed=i, p_during=0.05)
        t0 = ev[0]["start_ts"]
        runs[f"run{i}"] = {"own": ev, "t0": t0, "t1": t0 + 110}
    rows = predict.build(runs, width=5.0, info="O1")
    r = predict.evaluate(rows)
    assert set(r["train_runs"]).isdisjoint(r["test_runs"]) and max(r["train_runs"]) < min(r["test_runs"])
    assert {"base_rate", "last_value", "ewma", "logistic"} <= set(r["models"])
