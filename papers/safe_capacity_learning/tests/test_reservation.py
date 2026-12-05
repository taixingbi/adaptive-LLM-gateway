"""E1 reservation characterisation: unit + integration tests (no AWS)."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from slc.reservation import analysis as an
from slc.reservation import cloudwatch as cwm
from slc.reservation import readiness, runner
from slc.reservation.client import Guard, GuardLimits, invoke_stream, run_open_loop
from slc.reservation.fake import FakeProviderConfig, FakeStreamClient, simulate_open_loop
from slc.reservation.prompts import build_prompt, estimate_tokens, prompt_set
from slc.reservation.quota import LoadPoint, feasibility_table, final_consumption, initial_reservation
from slc.reservation.schedule import Segment, block_order, poisson_schedule, schedule_signature, segmented_schedule

CFG = runner.load_config()


# -- quota arithmetic ---------------------------------------------------------
def test_reservation_and_consumption_formulas() -> None:
    assert [initial_reservation(500, m) for m in (128, 512, 1024, 4096)] == [628, 1012, 1524, 4596]
    assert final_consumption(500, 100) == 600
    assert final_consumption(1000, 100, burndown_rate=5) == 1500  # AWS worked example
    assert final_consumption(500, 100, cache_write_tokens=50) == 650  # cache writes count
    # cache reads are not a parameter at all: they never count toward quota


def test_feasibility_inconclusive_at_historical_400_rpm() -> None:
    rows = feasibility_table(CFG, quota_tpm=8e6, quota_rpm=400)
    assert all(r["regime"] == "not-sensitive" for r in rows)


def test_feasibility_window_discriminating_only_for_large_max_tokens_at_4000_rpm() -> None:
    rows = {r["label"]: r for r in feasibility_table(CFG, quota_tpm=8e6, quota_rpm=4000)}
    assert rows["E1-D@0.8xRPM"]["regime"] == "window-discriminating"
    assert rows["E1-A@0.8xRPM"]["regime"] == "not-sensitive"


def test_outstanding_gap_littles_law() -> None:
    lp = LoadPoint("x", rpm=600, input_tokens=500, max_tokens=4096, output_tokens=100, latency_s=2.0, quota_tpm=8e6)
    assert lp.in_flight == pytest.approx(20)
    assert lp.outstanding_gap_tokens == pytest.approx(20 * (4596 - 600))


# -- prompts / schedules -----------------------------------------------------
def test_prompts_deterministic_and_about_500_tokens() -> None:
    assert prompt_set(16) == prompt_set(16)
    assert len(set(prompt_set(16))) == 16
    assert all(400 <= estimate_tokens(p) <= 650 for p in prompt_set(16)), [estimate_tokens(p) for p in prompt_set(3)]
    assert "exactly 8 numbered points" in build_prompt(0)


def test_schedule_identical_across_treatments_and_seeded() -> None:
    a = poisson_schedule(rpm=600, duration_s=60, seed="7:rate:rpm0.5:1", n_prompts=16)
    b = poisson_schedule(rpm=600, duration_s=60, seed="7:rate:rpm0.5:1", n_prompts=16)
    c = poisson_schedule(rpm=600, duration_s=60, seed="7:rate:rpm0.5:2", n_prompts=16)
    assert schedule_signature(a) == schedule_signature(b) != schedule_signature(c)
    assert 450 <= len(a) <= 750
    plan = runner.plan_e1(CFG, quota_rpm=4000, sweeps=("rate",))
    seeds = {(r.level, r.rep): set() for r in plan}
    for r in plan:
        seeds[(r.level, r.rep)].add(r.schedule_seed)
    assert all(len(s) == 1 for s in seeds.values())  # one schedule per block, shared by all treatments


def test_block_order_is_randomized_permutation() -> None:
    ts = ["E1-A", "E1-B", "E1-C", "E1-D"]
    orders = [tuple(block_order(ts, seed=1, sweep="rate", level="rpm0.5", rep=r)) for r in range(1, 6)]
    assert all(sorted(o) == ts for o in orders)
    assert len(set(orders)) > 1
    assert orders[0] == tuple(block_order(ts, seed=1, sweep="rate", level="rpm0.5", rep=1))


def test_segmented_schedule_for_background_load() -> None:
    segs = [Segment(0, 60, 120, max_tokens=128), Segment(60, 120, 0), Segment(120, 180, 240, max_tokens=4096)]
    arr = segmented_schedule(segs, seed="bg", n_prompts=4)
    assert not any(60 <= a.t < 120 for a in arr)
    assert all(a.max_tokens == 128 for a in arr if a.t < 60)
    assert all(a.max_tokens == 4096 for a in arr if a.t >= 120)
    assert sum(1 for a in arr if a.t >= 120) > sum(1 for a in arr if a.t < 60)


# -- client ------------------------------------------------------------------
def _invoke(client, max_tokens=512):
    return invoke_stream(client, model_id="us.amazon.nova-micro-v1:0", prompt="p", max_tokens=max_tokens,
                         inference_config={"temperature": 0.0}, burndown_rate=1.0,
                         meta={"seq": 0, "planned_input_tokens": 500})


def test_invoke_success_records_all_fields() -> None:
    fc = FakeStreamClient(output_tokens=100, input_tokens=500)
    ev = _invoke(fc)
    assert ev["success"] and ev["http_status"] == 200 and ev["retry_count"] == 0
    assert ev["ttft_ms"] is not None and ev["e2e_ms"] >= ev["ttft_ms"]
    assert (ev["input_tokens"], ev["output_tokens"], ev["stop_reason"]) == (500, 100, "end_turn")
    assert ev["nominal_reservation"] == 1012 and ev["estimated_consumption"] == 600
    assert ev["reservation_minus_consumption"] == 412
    assert fc.calls[0]["inferenceConfig"]["maxTokens"] == 512
    assert fc.calls[0]["modelId"] == "us.amazon.nova-micro-v1:0"


def test_truncation_reported_via_stop_reason() -> None:
    ev = _invoke(FakeStreamClient(output_tokens=200), max_tokens=128)
    assert ev["stop_reason"] == "max_tokens" and ev["output_tokens"] == 128


def test_throttle_recorded_once_not_retried() -> None:
    fc = FakeStreamClient(error=("ThrottlingException", "Too many requests, please wait"))
    ev = _invoke(fc)
    assert len(fc.calls) == 1
    assert ev["throttled"] and ev["http_status"] == 429 and not ev["daily_quota_exhausted"] and not ev["success"]
    assert ev["nominal_reservation"] == 1012 and ev["estimated_consumption"] is None


def test_daily_quota_flagged_and_stops_guard() -> None:
    ev = _invoke(FakeStreamClient(error=("ThrottlingException", "Too many tokens per day, please wait")))
    assert ev["daily_quota_exhausted"]
    g = _guard()
    g.record_outcome(ev)
    assert g.daily_quota_hit and g.stopped_reason == "daily-quota-exhausted"
    assert not g.admit(600, 500, 100)


def test_in_stream_exception_classified() -> None:
    ev = _invoke(FakeStreamClient(stream_error="throttlingException"))
    assert ev["throttled"] and ev["error_code"] == "ThrottlingException"
    ev = _invoke(FakeStreamClient(stream_error="modelStreamErrorException"))
    assert not ev["throttled"] and ev["error_code"] == "ModelStreamErrorException" and not ev["success"]


def _guard(tmp_stop=None, **kw) -> Guard:
    lim = dict(max_requests=100, max_reserved_tokens=1e9, max_cost_usd=10.0, max_duration_s=1e6,
               input_per_million=0.035, output_per_million=0.14, stop_file=tmp_stop)
    lim.update(kw)
    return Guard(GuardLimits(**lim))


def test_guard_limits() -> None:
    g = _guard(max_requests=2)
    assert g.admit(600, 500, 100) and g.admit(600, 500, 100) and not g.admit(600, 500, 100)
    assert g.stopped_reason == "max-requests"
    g = _guard(max_reserved_tokens=1000)
    assert g.admit(628, 500, 100) and not g.admit(628, 500, 100) and g.stopped_reason == "max-reserved-tokens"
    g = _guard(max_cost_usd=1e-5)
    assert not g.admit(628, 500, 100) and g.stopped_reason == "max-estimated-cost"
    g = _guard(max_duration_s=-1)
    assert not g.admit(628, 500, 100) and g.stopped_reason == "max-duration"


def test_emergency_stop_file(tmp_path) -> None:
    stop = tmp_path / "STOP"
    g = _guard(tmp_stop=stop)
    assert g.admit(600, 500, 100)
    stop.write_text("stop")
    assert not g.admit(600, 500, 100) and g.stopped_reason == "emergency-stop-file"


def test_sustained_throttling_aborts() -> None:
    g = _guard(throttle_window_s=1.0)
    g.started -= 5.0  # run has lasted longer than the window
    for _ in range(25):
        g.record_outcome({"throttled": True})
    assert g.stopped_reason == "sustained-throttling"


def test_open_loop_sends_each_scheduled_request_once() -> None:
    arr = poisson_schedule(rpm=1200, duration_s=3, seed="x", n_prompts=4)
    fc = FakeStreamClient()
    events = run_open_loop(fc, arr, prompts=prompt_set(4), planned_input_tokens=500, planned_output_tokens=100,
                           max_tokens=1024, model_id="us.amazon.nova-micro-v1:0", inference_config={},
                           burndown_rate=1.0, guard=_guard(max_requests=10_000), max_workers=8,
                           meta={"treatment": "E1-C"}, sleep=lambda s: None)
    assert [e["seq"] for e in events] == [a.seq for a in arr]
    assert len(fc.calls) == len(arr)
    assert all(e["max_tokens"] == 1024 and e["retry_count"] == 0 for e in events)


# -- synthetic provider + end-to-end analysis ----------------------------------
def _small_cfg():
    cfg = copy.deepcopy(CFG)
    cfg["design"].update({"repetitions": 3, "run_duration_s": 150, "warmup_s": 30})
    return cfg


@pytest.mark.parametrize("model,expected", [("window", "RESERVATION_EFFECT_DETECTED"),
                                            ("none", "NO_EFFECT_DETECTED_AT_SENSITIVE_LEVELS"),
                                            ("inflight", "NO_EFFECT_DETECTED_AT_SENSITIVE_LEVELS")])
def test_pipeline_distinguishes_quota_models(model, expected, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "SUMMARIES_DIR", tmp_path / "s")
    monkeypatch.setattr(runner, "PLOTS_DIR", tmp_path / "p")
    res = runner.dry_run(_small_cfg(), quota_models=(model,), quota_rpm=4000, campaign="t", root=tmp_path / "r")
    assert res[model]["conclusion"]["label"] == expected
    assert len(res[model]["plots"]) == 4
    meta = json.loads(next((tmp_path / "r").rglob("metadata.json")).read_text())
    assert meta["mode"] == "synthetic" and meta["quota_model"] == model and meta["model_id"] == "us.amazon.nova-micro-v1:0"


def test_inconclusive_when_far_below_quota(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "SUMMARIES_DIR", tmp_path / "s")
    monkeypatch.setattr(runner, "PLOTS_DIR", tmp_path / "p")
    res = runner.dry_run(_small_cfg(), quota_models=("window",), quota_rpm=400, campaign="t", root=tmp_path / "r")
    assert res["window"]["conclusion"]["label"] == "INCONCLUSIVE"


def test_window_model_throttles_large_reservations_only() -> None:
    arr = poisson_schedule(rpm=3200, duration_s=120, seed="s", n_prompts=16)
    fcfg = FakeProviderConfig(quota_model="window", quota_tpm=8e6)
    a = simulate_open_loop(arr, input_tokens=[500], max_tokens=128, cfg=fcfg, seed="a")
    d = simulate_open_loop(arr, input_tokens=[500], max_tokens=4096, cfg=fcfg, seed="a")
    sa = an.summarize_run(a, warmup_s=0, duration_s=120)
    sd = an.summarize_run(d, warmup_s=0, duration_s=120)
    assert sa["provider_429_rate"] == 0 and sd["provider_429_rate"] > 0.3
    assert sa["mean_output_tokens"] == pytest.approx(sd["mean_output_tokens"], abs=3)
    assert all(e["synthetic"] for e in a)


def test_summarize_excludes_warmup_and_computes_ratios() -> None:
    evs = []
    for i in range(10):
        evs.append({"scheduled_t": i * 10.0, "success": True, "throttled": False, "ttft_ms": 100.0 + i, "e2e_ms": 500.0,
                    "input_tokens": 500, "output_tokens": 100, "stop_reason": "end_turn", "nominal_reservation": 1524,
                    "estimated_consumption": 600, "dispatch_lag_ms": 1.0, "retry_count": 0})
    s = an.summarize_run(evs, warmup_s=30, duration_s=100)
    assert s["requests"] == 7
    assert s["reservation_to_consumption_ratio"] == pytest.approx(1524 / 600)
    assert s["reservation_minus_consumption"] == pytest.approx(924)
    assert s["actual_tpm"] == pytest.approx(7 * 600 / (70 / 60))


def test_paired_difference_t_interval() -> None:
    p = an.paired([0.1, 0.2, 0.1, 0.0, 0.1], [0.3, 0.4, 0.35, 0.2, 0.25])
    diffs = [0.2, 0.2, 0.25, 0.2, 0.15]
    assert p["mean_diff"] == pytest.approx(sum(diffs) / 5)
    lo, hi = p["t_ci95"]
    assert lo > 0 and hi > lo
    assert p["boot_ci95"][0] <= p["mean_diff"] <= p["boot_ci95"][1]


def test_validity_flags_truncation_and_lag() -> None:
    block = {"E1-A": {"truncation_rate": 0.05, "mean_output_tokens": 100, "dispatch_lag_p99_ms": 10, "max_retry_count": 0},
             "E1-D": {"truncation_rate": 0.0, "mean_output_tokens": 125, "dispatch_lag_p99_ms": 900, "max_retry_count": 1}}
    v = an.validity(block, CFG)
    assert not v["valid"]
    text = " ".join(v["flags"])
    assert "truncation" in text and "output mean" in text and "dispatch lag" in text and "retries" in text


# -- plan / guardrails / readiness ----------------------------------------------
def test_quota_aware_plan_has_rate_caps_and_fits_400_rpm() -> None:
    runs = runner.plan_e1(CFG, quota_rpm=400)
    conc = [r for r in runs if r.sweep == "concurrency"]
    assert conc and all(r.rpm_cap in (100, 320) for r in conc)
    assert runner.check_plan(CFG, runs, tokens_per_day=150e6) == []
    big = runner.plan_e1(CFG, quota_rpm=4000)
    assert any("max_requests_per_campaign" in i for i in runner.check_plan(CFG, big, tokens_per_day=150e6))


def test_daily_token_budget_guard() -> None:
    runs = runner.plan_e1(CFG, quota_rpm=4000, sweeps=("rate",))
    assert any("tokens/day" in i for i in runner.check_plan(CFG, runs, tokens_per_day=1e6))


def test_formal_run_requires_verified_assumptions() -> None:
    unverified = copy.deepcopy(CFG)
    unverified["quota_assumptions"]["verified"] = False
    with pytest.raises(SystemExit, match="quota_assumptions.verified"):
        runner.require_verified(unverified)
    cfg = copy.deepcopy(CFG)
    cfg["quota_assumptions"]["verified"] = True
    runner.require_verified(cfg)  # pricing verified in E0
    cfg["pricing_assumptions"]["verified"] = False
    with pytest.raises(SystemExit, match="pricing"):
        runner.require_verified(cfg)


def test_e0_prints_without_calling(capsys) -> None:
    def boom(*a, **k):
        raise AssertionError("must not run")

    assert readiness.run_e0("us-east-2", "us.amazon.nova-micro-v1:0", execute=False, runner=boom)["status"] == "not_run"
    out = capsys.readouterr().out
    assert "get-inference-profile --region us-east-2 --inference-profile-identifier us.amazon.nova-micro-v1:0" in out
    assert "stream-smoke" in out and "list-metrics" in out


def _e0_runner(profile_status="ACTIVE", smoke_err=None, calls=None):
    quotas = [
        {"QuotaName": "Cross-Region model inference tokens per minute for Amazon Nova Micro", "QuotaCode": "L-DC7FF66C", "Value": 8e6},
        {"QuotaName": "Cross-Region model inference requests per minute for Amazon Nova Micro", "QuotaCode": "L-3F110E0F", "Value": 4000.0},
    ]
    per_day = [{"QuotaName": "Model invocation max tokens per day for Amazon Nova Micro", "QuotaCode": "L-D2912E70", "Value": 5.76e9}]
    metrics = {"Metrics": [{"MetricName": "InvocationThrottles", "Dimensions": [{"Name": "ModelId", "Value": "us.amazon.nova-micro-v1:0"}]}]}

    def run(argv, **kw):
        if calls is not None:
            calls.append(argv)
        joined = " ".join(argv)
        if "get-inference-profile" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"status": profile_status}), stderr="")
        if "Nova Micro" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps(quotas), stderr="")
        if "per day" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps(per_day), stderr="")
        if "converse" in joined and smoke_err:
            return SimpleNamespace(returncode=254, stdout="", stderr=smoke_err)
        if "list-metrics" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps(metrics), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    return run


def test_e0_ok_records_quotas_and_dimensions(tmp_path) -> None:
    rec = readiness.run_e0("us-east-2", "us.amazon.nova-micro-v1:0", execute=True, runner=_e0_runner(), out=tmp_path / "e0.json")
    assert rec["status"] == "ok"
    q = rec["findings"]["quotas"]
    assert q["cris_tpm"]["value"] == 8e6 and q["cris_rpm"]["value"] == 4000 and q["tokens_per_day"]["value"] == 5.76e9
    assert rec["findings"]["cloudwatch_model_dimensions"] == {"us.amazon.nova-micro-v1:0": ["InvocationThrottles"]}
    assert readiness.require_ready(tmp_path / "e0.json")["status"] == "ok"


def test_e0_profile_not_active_fails(tmp_path) -> None:
    rec = readiness.run_e0("us-east-2", "us.amazon.nova-micro-v1:0", execute=True, runner=_e0_runner("INACTIVE"), out=tmp_path / "e0.json")
    assert rec["status"] == "failed"
    with pytest.raises(SystemExit):
        readiness.require_ready(tmp_path / "e0.json")


def test_e0_daily_quota_stops_immediately(tmp_path) -> None:
    calls: list = []
    with pytest.raises(readiness.QuotaBlocked):
        readiness.run_e0("us-east-2", "us.amazon.nova-micro-v1:0", execute=True,
                         runner=_e0_runner(smoke_err="ThrottlingException: Too many tokens per day", calls=calls), out=tmp_path / "e0.json")
    assert sum(1 for c in calls if "converse" in c) == 1
    assert not any("stream-smoke" in c for c in calls)
    assert json.loads((tmp_path / "e0.json").read_text())["status"] == "quota_blocked"


def test_stale_e0_refused(tmp_path) -> None:
    p = tmp_path / "e0.json"
    p.write_text(json.dumps({"status": "ok", "checked_at": (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()}))
    with pytest.raises(SystemExit, match="old"):
        readiness.require_ready(p)


# -- CloudWatch --------------------------------------------------------------
def test_cloudwatch_queries_cover_dimension_variants() -> None:
    qs = cwm.build_queries("us.amazon.nova-micro-v1:0")
    labels = {q["Label"] for q in qs}
    for v in ("profile", "base_model", "account"):
        assert f"{v}_EstimatedTPMQuotaUsage" in labels and f"{v}_InvocationThrottles" in labels
    assert f"profile_TimeToFirstToken_p99" in labels
    ids = [q["Id"] for q in qs]
    assert len(ids) == len(set(ids)) and all(i[0].islower() for i in ids)
    dims = {tuple(d["Value"] for d in q["MetricStat"]["Metric"]["Dimensions"]) for q in qs}
    assert dims == {("us.amazon.nova-micro-v1:0",), ("amazon.nova-micro-v1:0",), ()}


class _FakeCW:
    def __init__(self):
        self.calls = 0

    def get_metric_data(self, **kw):
        self.calls += 1
        ts = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        if "NextToken" not in kw:
            return {"MetricDataResults": [{"Label": "profile_Invocations", "Timestamps": [ts], "Values": [10.0], "StatusCode": "Complete"}], "NextToken": "n"}
        return {"MetricDataResults": [{"Label": "profile_InvocationThrottles", "Timestamps": [ts], "Values": [2.0], "StatusCode": "Complete"}]}


def test_cloudwatch_fetch_paginates_and_records_fetch_time(tmp_path) -> None:
    c = cwm.CloudWatchCollector(_FakeCW(), "us.amazon.nova-micro-v1:0", tmp_path / "cw.jsonl")
    rows = c.fetch(datetime(2026, 12, 4, 11, 58, tzinfo=timezone.utc), datetime(2026, 12, 4, 12, 5, tzinfo=timezone.utc))
    assert c.client.calls == 2 and len(rows) == 2 and all("fetched_at" in r for r in rows)
    assert len((tmp_path / "cw.jsonl").read_text().splitlines()) == 2


def test_reporting_delay_and_latest_value() -> None:
    rows = [
        {"label": "x", "period_start": "2026-12-04T12:00:00+00:00", "value": 5, "fetched_at": "2026-12-04T12:03:00+00:00"},
        {"label": "x", "period_start": "2026-12-04T12:00:00+00:00", "value": 7, "fetched_at": "2026-12-04T12:05:00+00:00"},
    ]
    assert cwm.reporting_delays(rows) == [120.0]
    assert cwm.per_minute_series(rows, "x") == {"2026-12-04T12:00:00+00:00": 7}
