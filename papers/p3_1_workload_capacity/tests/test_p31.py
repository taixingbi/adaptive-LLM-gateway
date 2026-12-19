"""Offline tests for P3.1 (no AWS)."""

from __future__ import annotations

import collections
import copy
import json
import time

import numpy as np
import pytest

from p31 import analysis as A
from p31 import design as D
from p31 import runner as R
from p31 import sweep as S
from p31 import synth
from p31.budget import calibration_estimate, estimate
from p31.workload import WORKLOADS, ladder, load_config, quota_ceiling, ramp_offsets, segment_rows, split_rows

CFG = load_config()


# --- configuration and gate ------------------------------------------------------------------------
def test_config_unchanged_environment_and_matrix():
    assert CFG["model_id"] == "us.amazon.nova-micro-v1:0" and CFG["source_region"] == "us-east-1"
    assert CFG["common"]["temperature"] == 0.0 and CFG["common"]["sdk_retries"] == 0 and CFG["common"]["streaming"]
    t = {w: (CFG["workloads"][w]["input_target"], CFG["workloads"][w]["output_target"]) for w in WORKLOADS}
    assert t == {"W1": (500, 128), "W2": (4000, 128), "W3": (500, 1000), "W4": (4000, 1000)}
    for w in WORKLOADS:
        p = CFG["workloads"][w]
        assert p["max_tokens"] >= 1.5 * p["output_target"]                       # cap, not a target
        assert set(p["slo"]) == {"ttft_ms", "tpot_ms", "e2e_ms"}
    assert CFG["campaign"]["load_levels"] == {"light": 0.2, "medium": 0.6, "heavy": 0.9}


def test_gate_scopes_are_separate():
    closed = copy.deepcopy(CFG)
    closed["approval"].update(approved=False, approved_by=None, approved_utc=None, scope=[])
    assert R.approval_problems(closed, "sweep")                                   # an unapproved config is refused
    ok = copy.deepcopy(CFG)
    ok["approval"].update(approved=True, approved_by="x", approved_utc="2026-12-07T00:00:00Z", scope=["workload_calibration"])
    R.require(ok, "workload_calibration")
    for s in ("sweep", "campaign"):
        with pytest.raises(R.Blocked):
            R.require(ok, s)


# --- workload, schedules, ceilings -----------------------------------------------------------------
def test_ramp_has_no_bursts_and_steady_spacing():
    r = ramp_offsets(40, 10)
    assert len(r) == 200 and all(b > a for a, b in zip(r, r[1:])) and r[-1] < 10
    rows = segment_rows(workload="W1", phase="measure", rate=40, duration_s=30, start=5, ramp_s=10)
    steady = [x["t"] for x in rows if x["phase"] == "measure"]
    assert len(steady) == 1200 and np.allclose(np.diff(steady), 1 / 40)
    assert min(steady) == pytest.approx(15) and all(x["t"] >= 5 for x in rows)
    parts = split_rows(rows, 4)
    assert sum(len(p) for p in parts) == len(rows) and len({(x["phase"], x["seq"]) for p in parts for x in p}) == len(rows)


def test_quota_ceiling_keeps_planned_use_at_or_below_80_percent():
    q = CFG["applied_quotas"]
    for w in WORKLOADS:
        c = quota_ceiling(CFG, w)
        p = CFG["workloads"][w]
        assert c["rps"] * 60 <= 0.8 * q["rpm"] + 1e-6
        assert c["rps"] * 60 * (p["input_target"] + p["max_tokens"]) <= 0.8 * q["tpm"] + 1e-3
        lad = ladder(CFG, w)
        assert lad[-1] == pytest.approx(c["rps"], abs=0.01) and max(lad) <= c["rps"] + 0.01
        assert all(b > a for a, b in zip(lad, lad[1:]))
    assert quota_ceiling(CFG, "W1")["binding"] == "rpm" and quota_ceiling(CFG, "W4")["binding"] == "tpm"


# --- sweep logic ----------------------------------------------------------------------------------
def _summ(**kw):
    s = {"n_cap_skipped": 0, "n_429": 0, "n_429_by_cause": {}, "slo_attainment": 0.99, "error_share": 0.0,
         "achieved_ratio": 1.0, "client": {"dispatch_lag_p99_ms": 1.0, "worker_cpu_p95_cores": 0.3, "client_provider_gap_p50_ms": 4.0}}
    s.update(kw)
    return s


def test_classify_order_of_rules():
    assert S.classify(_summ(), CFG)[0] == "pass"
    assert S.classify(_summ(slo_attainment=0.9), CFG)[0] == "fail_performance"
    assert S.classify(_summ(error_share=0.02), CFG)[0] == "fail_performance"
    assert S.classify(_summ(n_429=3, n_429_by_cause={"tpm": 3}), CFG)[0] == "throttled_quota"
    assert S.classify(_summ(n_429=1, n_429_by_cause={"unknown": 1}), CFG)[0] == "throttled_unknown"
    bad = _summ(n_429=3, n_429_by_cause={"tpm": 3})
    bad["client"]["dispatch_lag_p99_ms"] = 500
    assert S.classify(bad, CFG)[0] == "client_invalid"                            # client problems take precedence


def _drive(lad, outcome):
    h = []
    while True:
        d = S.plan_next(h, lad, CFG)
        if d["action"] == "done":
            return h, d
        h.append({"rate": d["rate"], "kind": d["kind"], "status": outcome(d["rate"], d["kind"], h)})


def test_sweep_all_pass_is_a_lower_bound_at_the_ceiling():
    lad = ladder(CFG, "W2")
    h, d = _drive(lad, lambda r, k, h: "pass")
    assert d["c_ref"] == lad[-1] and d["lower_bound"] and d["limit"] == "quota-safe ceiling"
    assert sum(1 for x in h if x["kind"] == "confirm") == 2 and max(x["rate"] for x in h) <= lad[-1]


def test_sweep_performance_boundary_midpoint_and_confirmation():
    lad = ladder(CFG, "W3")
    h, d = _drive(lad, lambda r, k, h: "pass" if r < 25 else "fail_performance")
    assert d["limit"] == "performance" and not d["lower_bound"] and d["c_ref"] < 25
    mids = [x for x in h if x["kind"] == "midpoint"]
    assert len(mids) == 1 and mids[0]["rate"] == pytest.approx((21.52 + 30.13) / 2, abs=0.01)
    assert d["c_ref"] == 21.52                                                    # midpoint 25.83 failed


def test_sweep_never_goes_above_a_429_and_walks_down_after_failed_confirmation():
    lad = ladder(CFG, "W4")
    first_429 = {}

    def out(r, k, h):
        if r >= 15:
            first_429.setdefault("r", r)
            return "throttled_quota"
        if k == "confirm" and r > 10 and sum(1 for x in h if x["kind"] == "confirm" and x["rate"] == r) == 1:
            return "fail_performance"
        return "pass"
    h, d = _drive(lad, out)
    assert max(x["rate"] for x in h) == first_429["r"]
    # midpoint 13.18 passes; every rate > 10 fails its 2nd confirmation -> walk down 13.18 -> 10.98 -> 7.84
    assert [x["rate"] for x in h if x["kind"] == "midpoint"] == [13.18]
    assert d["limit"] == "quota (429)" and d["c_ref"] == 7.84 and d["reason"].endswith("failed confirmation")


def test_sweep_first_step_failure_and_client_limit():
    lad = ladder(CFG, "W1")
    _, d = _drive(lad, lambda r, k, h: "fail_performance")
    assert d["c_ref"] is None
    h, d = _drive(lad, lambda r, k, h: "client_invalid" if r > 20 else "pass")
    assert d["lower_bound"] and d["limit"].startswith("client") and not any(x["kind"] == "midpoint" for x in h)


# --- design ---------------------------------------------------------------------------------------
def test_schedule_is_counterbalanced_and_deterministic():
    s = D.schedule(CFG)
    assert len(s) == 72 and s == D.schedule(CFG)
    c = collections.Counter(x["condition"] for x in s)
    assert set(c.values()) == {6} and len(c) == 12
    assert all(len({x["condition"] for x in s if x["block"] == b}) == 12 for b in range(6))
    assert set(collections.Counter((x["condition"], x["slot"] // 4) for x in s).values()) == {2}
    assert set(collections.Counter((x["condition"], x["probe_first"]) for x in s).values()) == {3}
    assert set(collections.Counter((x["block"], x["probe_first"]) for x in s).values()) == {6}
    nxt = collections.Counter((a["condition"], b["condition"]) for a, b in zip(s, s[1:]) if a["block"] == b["block"])
    assert max(nxt.values()) <= 2                                                 # no fixed neighbour


def test_timeline_fits_and_phases_do_not_overlap():
    assert D.timeline_problems(CFG) == []
    for pf in (True, False):
        rows = D.session_rows(CFG, {"workload": "W3", "probe_first": pf}, 48.0, CFG["campaign"]["measure_s_max"])
        pr = [r["t"] for r in rows if r["phase"] == "probe"]
        me = [r["t"] for r in rows if r["phase"].startswith("measure")]
        assert (max(pr) + 60 <= min(me)) if pf else (max(me) + 120 + 60 <= min(pr))


def test_daily_quota_feasibility_and_fallbacks():
    ceil = {w: quota_ceiling(CFG, w)["rps"] for w in WORKLOADS}
    one = D.solve_measure_s(CFG, ceil, "one_day")
    assert not one["feasible"]                                                    # 72 near-quota sessions do not fit 24 h
    two = D.solve_measure_s(CFG, ceil, "two_day")
    assert two["feasible"] and two["tokens"]["tokens_worst_per_24h"] <= CFG["campaign"]["token_budget_worst"]
    assert D.blocks_per_24h(CFG, "two_day") == 3 and D.blocks_per_24h(CFG, "one_day") == 6
    d = D.freeze_design(CFG, ceil)
    assert d["branch"].startswith("C2") and d["measure_s"] == two["measure_s"]
    fx = copy.deepcopy(CFG)
    fx["campaign"]["fallback_if_infeasible"] = "fixed_load"
    d3 = D.freeze_design(fx, ceil)
    assert d3["branch"].startswith("C3") and "not of capacity" in d3["level_label"] and d3["measure_s"] == 60
    st = copy.deepcopy(CFG)
    st["campaign"]["fallback_if_infeasible"] = "stop"
    assert D.freeze_design(st, ceil)["feasible"] is False
    small = {w: v * 0.3 for w, v in ceil.items()}
    assert D.freeze_design(CFG, small)["branch"].startswith("C1")
    assert D.freeze_design(CFG, ceil)["design_hash"] == D.freeze_design(CFG, ceil)["design_hash"]


def test_calibration_budget_requires_two_days():
    cal = calibration_estimate(CFG)
    guard = CFG["applied_quotas"]["cross_model_tokens_per_day"] - CFG["safety"]["cross_model_headroom_tokens"]
    assert cal["tokens_worst"] > guard
    for day in CFG["calibration_days"]:
        assert sum(cal["per_workload"][w]["tokens_worst"] for w in day) <= guard
    assert sorted(w for d in CFG["calibration_days"] for w in d) == list(WORKLOADS)
    e = estimate(CFG)
    assert e["total_usd_worst"] <= CFG["caps"]["cost_usd_total"]


# --- runner helpers -------------------------------------------------------------------------------
def test_a0_check_and_single_adjustment():
    good = {"n_ok": 48, "n_sent": 48, "input_tokens_mean": 505.0, "output_tokens": {"p50": 130, "p99": 160}}
    assert R.a0_check(good, CFG, "W1", max_tokens_stops=0) == ([], None)
    bad = {"n_ok": 48, "n_sent": 48, "input_tokens_mean": 4400.0, "output_tokens": {"p50": 80, "p99": 100}}
    probs, adj = R.a0_check(bad, CFG, "W2", max_tokens_stops=0)
    assert len(probs) == 2 and adj["padding_sentences"] < CFG["workloads"]["W2"]["padding_sentences"] and adj["points"] > 8


def test_slot_plan_marks_missed_and_never_shifts():
    des = D.freeze_design(CFG, {w: quota_ceiling(CFG, w)["rps"] * 0.3 for w in WORKLOADS})
    t0 = 1_000_000.0
    plan = R.slot_plan(t0, CFG, des, {}, t0 + 1300)
    assert plan[0] == (0, t0, "missed") and plan[1] == (1, t0 + 1200, "missed") and plan[2] == (2, t0 + 2400, "run")
    plan2 = R.slot_plan(t0, CFG, des, {0: "missed", 1: "missed"}, t0 + 1300)
    assert plan2[0][:2] == (2, t0 + 2400)
    assert len(R.slot_plan(t0, CFG, des, {}, t0)) == 72


def test_a4_reschedule_runs_each_session_once_in_start_order(tmp_path):
    des = D.freeze_design(CFG, {w: quota_ceiling(CFG, w)["rps"] * 0.3 for w in WORKLOADS})
    t0 = 1_000_000.0
    late = t0 + 10 * 86400.0
    rs = {58: late + 86400 - 4 * 3600 + 1200, 59: late + 86400 - 4 * 3600 + 2400}       # evening, after block 6
    rs.update({i: late + (i - 60) * 1200.0 for i in range(60, 72)})                      # block 6 first
    (tmp_path / "reschedule.json").write_text(json.dumps({"start_ts": {str(k): v for k, v in rs.items()}}))
    assert R.load_reschedule(tmp_path) == rs and R.load_reschedule(tmp_path / "none") == {}
    rows = [{"index": i, "status": "completed"} for i in range(58)] + [{"index": 58, "status": "blocked"}]
    done = R.done_status(rows, rs)
    assert 58 not in done and len(done) == 58                                            # s0..s57 done, s58 pending
    plan = R.slot_plan(t0, CFG, des, done, late - 60, rs)
    assert [p[0] for p in plan] == list(range(60, 72)) + [58, 59]                         # sorted by start time
    assert all(a == "run" for *_, a in plan)
    # a rescheduled run is attempted once: its own record (any status) removes it from the plan
    rows += [{"index": 60, "status": "blocked", "rescheduled": True}, {"index": 58, "status": "completed", "rescheduled": True}]
    plan2 = R.slot_plan(t0, CFG, des, R.done_status(rows, rs), late + 7200, rs)
    assert 60 not in [p[0] for p in plan2] and 58 not in [p[0] for p in plan2]


def test_load_run_keeps_latest_record_per_session(tmp_path):
    (tmp_path / "sessions.jsonl").write_text(
        json.dumps({"index": 3, "status": "blocked"}) + "\n" + json.dumps({"index": 1, "status": "missed"}) + "\n"
        + json.dumps({"index": 3, "status": "completed", "rescheduled": True}) + "\n")
    rows, ev, _ = A.load_run(tmp_path)
    assert [(r["index"], r["status"], r.get("rescheduled")) for r in rows] == [(1, "missed", None), (3, "completed", True)]


def test_other_traffic_and_heartbeat(tmp_path):
    ts = "2026-12-07T15:00:00+00:00"
    cw = [{"label": "account_Invocations", "ts": ts, "value": 50.0}, {"label": "profile_Invocations", "ts": ts, "value": 30.0},
          {"label": "account_InputTokenCount", "ts": ts, "value": 1000.0}, {"label": "profile_InputTokenCount", "ts": ts, "value": 600.0}]
    from datetime import datetime
    t = datetime.fromisoformat(ts).timestamp()
    o = R.other_traffic(cw, t - 1, t + 60)
    assert o["other_invocations"] == 20 and o["other_tokens"] == 400
    assert R.other_traffic(cw, t + 60, t + 120)["other_invocations"] == 0
    p = tmp_path / "heartbeat.json"
    with R.Heartbeat(p, every=0.05) as hb:
        hb.set(stage="sweep", unit="W1 step 0")
        time.sleep(0.15)
        h = json.loads(p.read_text())
        assert h["stage"] == "sweep" and abs(time.time() - h["ts"]) < 1 and h["pid"] > 0
    assert json.loads(p.read_text())["stage"] == "exited"


def test_merge_worker_outputs(tmp_path):
    from p31.session import merge

    pre = tmp_path / "u"
    for i in range(2):
        (tmp_path / f"u.w{i}.requests.jsonl").write_text(json.dumps({"scheduled_ts": 2 - i, "worker": i, "cap_skipped": i == 1}) + "\n")
        (tmp_path / f"u.w{i}.samples.jsonl").write_text(json.dumps({"ts": i, "worker": i}) + "\n")
        (tmp_path / f"u.w{i}.meta.json").write_text(json.dumps({"worker": i, "n_sent": 1, "stop_reason": None if i else None}))
    m = merge(pre, 3)
    assert m["crashed"] and m["n_events"] == 2 and m["n_cap_skipped"] == 1
    ev = [json.loads(x) for x in open(f"{pre}.requests.jsonl")]
    assert [e["worker"] for e in ev] == [1, 0]


# --- analysis on synthetic data -------------------------------------------------------------------
def _run(**kw):
    rows, ev, _ = synth.campaign(CFG, max_requests=200, seed=5, **kw)
    A.mark_slo(ev, rows, CFG)
    return rows, ev, A.analyze(rows, ev, CFG)


def test_synthetic_is_labelled():
    rows, ev, _ = synth.campaign(CFG, max_requests=20, seed=1)
    assert all(r["synthetic"] for r in rows) and all(e["synthetic"] for v in ev.values() for e in v)
    steps, _ = synth.sweep(CFG)
    assert all(s["synthetic"] for s in steps)


def test_null_campaign_has_no_variability_order_or_excess_false_flags():
    _, _, a = _run(drift=0.0, amp=0.0, order=0.0, session_sd=0.0)
    assert max(v["est"] for v in a["tau_ttft_pct"].values()) < 3.0
    lo, hi = a["RQ1_amplification_heavy_minus_light_log"]["pooled"]["ci95"]
    assert lo <= 0.01 and hi >= -0.01
    o = a["RQ5_order_effects"]["probe_first_minus_last_measure_log"]
    assert o["ci95"][0] <= 0.005 and o["ci95"][1] >= -0.005
    for lv in D.LEVELS:
        assert a["RQ4_false_regressions_by_level"][lv]["N3"] <= 0.15


def test_planted_amplification_order_and_power_are_recovered():
    _, _, a = _run(drift=0.06, amp=1.0, order=0.03, session_sd=0.005)
    amp = a["RQ1_amplification_heavy_minus_light_log"]["pooled"]
    assert amp["est"] > 0.02 and amp["ci95"][0] > 0
    o = a["RQ5_order_effects"]["probe_first_minus_last_measure_log"]
    assert 0.015 < o["est"] < 0.045 and o["ci95"][0] > 0
    t = a["tau_ttft_pct"]
    assert np.mean([t[f"{w}-heavy"]["est"] for w in WORKLOADS]) > np.mean([t[f"{w}-light"]["est"] for w in WORKLOADS])
    assert a["RQ4_positive_controls_synthetic"]["0.2"]["heavy"]["N3"] > a["RQ4_false_regressions_by_level"]["heavy"]["N3"]


def test_holm_step_down():
    h = A.holm([0.01, 0.04, 0.03, 0.5], ["a", "b", "c", "d"])
    assert h["a"]["p_adj"] == pytest.approx(0.04) and h["a"]["reject"]
    assert h["c"]["p_adj"] == pytest.approx(0.09) and not h["c"]["reject"]
    assert h["b"]["p_adj"] == pytest.approx(0.09) and h["d"]["p_adj"] == pytest.approx(0.5)


def test_jackknife_of_constant_statistic_has_zero_width():
    tab = [{"block": b} for b in range(6)]
    r = A.block_boot(tab, lambda bl: 1.0)
    assert r["se"] == 0 and r["ci95"] == [1.0, 1.0]


def test_figures_synthetic(tmp_path):
    from p31.figures import all_figures

    steps, caps = synth.sweep(CFG, boundary={"W3": 40}, throttle_at={"W4": 19})
    rows, ev, _ = synth.campaign(CFG, c_ref={w: caps[w]["c_ref_rps"] for w in WORKLOADS}, max_requests=80, seed=2)
    A.mark_slo(ev, rows, CFG)
    a = A.analyze(rows, ev, CFG)
    tab = A.session_table(rows, ev)
    A.order_effects(tab)
    ps = all_figures(steps, caps, rows, ev, a, CFG, tmp_path, True, series_res=tab)
    assert len(ps) == 10 and all(p.exists() and p.stat().st_size > 10_000 for p in ps)


def test_adequacy_gate_a1():
    rt = {"W1-light": 1.0, "W3-heavy": 20.0}
    ok = D.adequacy(CFG, rt, 50, {"W1": 2000, "W3": 9000})
    assert ok["ok"] and ok["per_condition"]["W3-heavy"]["steady_s"] == 41.0
    bad = D.adequacy(CFG, {"W1-light": 0.4, "W3-heavy": 20.0}, 50, {"W3": 25000})
    assert not bad["ok"] and len(bad["problems"]) == 2                          # too few requests; too short a steady part


def test_steady_events_drop_settling_requests():
    rows = [{"index": 0, "probe_first": True, "workload": "W3"}]
    off = CFG["campaign"]["offsets"]["probe_first"]["measure"] + CFG["campaign"]["ramp_s"]
    ev = {0: [{"phase": "probe", "t": 40}, {"phase": "measure", "t": off + 1}, {"phase": "measure", "t": off + 9}]}
    kept = A.steady_events(rows, ev, CFG, {"W3": 5000})[0]
    assert [e["t"] for e in kept] == [40, off + 9]


def test_steady_only_sensitivity_runs_on_synthetic():
    rows, ev, _ = synth.campaign(CFG, max_requests=200, seed=5)
    A.mark_slo(ev, rows, CFG)
    r = A.analyze(rows, ev, CFG, e2e_p95_ms={"W1": 1500, "W2": 2000, "W3": 8000, "W4": 9000})
    assert all(np.isfinite(v["est"]) for v in r["sensitivity_steady_only"]["RQ1_amplification_log"].values())


def test_a0_check_accepts_real_step_summary():
    from p31.sweep import step_summary
    ev = [{"phase": "a0", "success": True, "input_tokens": 502, "output_tokens": o, "ttft_ms": 300, "tpot_ms": 4,
           "e2e_ms": 800, "in_flight_at_start": 1} for o in [100] * 48]
    summ = step_summary(ev, [], slo=CFG["workloads"]["W1"]["slo"], rate=0.5, steady_s=96, phase="a0")
    probs, adj = R.a0_check(summ, CFG, "W1", max_tokens_stops=0)
    assert summ["output_tokens"]["p50"] == 100 and probs and adj["points"] > CFG["workloads"]["W1"]["points"]


def test_a2_interpolation_w2_case():
    h = [{"points": 8, "summary": {"output_tokens": {"p50": 90.5}}}, {"points": 11, "summary": {"output_tokens": {"p50": 148.0}}}]
    assert R.a0_interpolate(h, 128) == 10
    assert R.a0_interpolate(h[:1], 128) is None
