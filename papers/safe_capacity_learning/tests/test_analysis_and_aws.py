"""Metrics, aggregation, config integrity, and AWS guardrails (no AWS calls)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from statistics import stdev
from types import SimpleNamespace

import pytest
import yaml

from slc import aws
from slc.aggregate import _eval_rule, add_regret, aggregate, load_runs
from slc.metrics import contraction_recovery, jain_index, per_tenant_goodput
from slc.paths import CONFIG_DIR

from app.capacity import defaults  # noqa: E402


# -- config integrity -------------------------------------------------------
def test_reward_weights_config_matches_gateway_defaults() -> None:
    cfg = yaml.safe_load((CONFIG_DIR / "reward_weights.yaml").read_text())
    assert cfg["weights"] == defaults.REWARD_WEIGHTS
    assert cfg["tail_ref_ms"] == defaults.TAIL_REF_MS and cfg["tail_clip"] == defaults.TAIL_CLIP


def test_controller_config_matches_gateway_defaults() -> None:
    cfg = yaml.safe_load((CONFIG_DIR / "controller.yaml").read_text())
    assert cfg["bounds"] == {"c0": defaults.C0_TPM, "c_min": defaults.C_MIN_TPM, "c_max": defaults.C_MAX_TPM}
    assert cfg["control_window_s"] == defaults.CONTROL_WINDOW_S
    assert cfg["rule_based_adaptive"] == {"alpha": defaults.RULE_ALPHA, "beta": defaults.RULE_BETA}
    b = cfg["safe_contextual_bandit"]
    assert tuple(b["actions"]) == defaults.ACTION_MULTIPLIERS
    assert {k: b[k] for k in defaults.BANDIT} == defaults.BANDIT
    shield = dict(cfg["shield"])
    shield["block_increase_on_any_pressure"] = float(shield["block_increase_on_any_pressure"])
    assert shield == defaults.SHIELD


def test_paper_parameters() -> None:
    assert (defaults.C0_TPM, defaults.C_MIN_TPM, defaults.C_MAX_TPM) == (100_000, 50_000, 2_000_000)
    assert (defaults.RULE_ALPHA, defaults.RULE_BETA, defaults.CONTROL_WINDOW_S) == (0.15, 0.7, 15.0)
    assert defaults.ACTION_MULTIPLIERS == (0.60, 0.80, 0.90, 1.00, 1.05, 1.15, 1.30)


# -- fairness / metrics -----------------------------------------------------
def test_jain_index() -> None:
    assert jain_index([1, 1, 1, 1]) == pytest.approx(1.0)
    assert jain_index([1, 0, 0, 0]) == pytest.approx(0.25)
    assert jain_index([0.5, 1.0]) == pytest.approx((1.5**2) / (2 * 1.25))
    assert jain_index([]) is None
    assert jain_index([0, 0]) == 1.0


def test_per_tenant_goodput_excludes_victim() -> None:
    reqs = [
        {"tenant_id": "a", "decision": "ADMIT", "slo_met": True},
        {"tenant_id": "a", "decision": "REJECT", "slo_met": False},
        {"tenant_id": "v", "decision": "ADMIT", "slo_met": True},
    ]
    assert per_tenant_goodput(reqs) == {"a": 0.5, "v": 1.0}
    assert per_tenant_goodput(reqs, {"v"}) == {"a": 0.5}


def test_contraction_and_recovery_times() -> None:
    trace = [{"t": 0, "capacity": 1000}, {"t": 15, "capacity": 1000}, {"t": 30, "capacity": 790},
             {"t": 45, "capacity": 490}, {"t": 60, "capacity": 700}, {"t": 75, "capacity": 950}]
    out = contraction_recovery(trace, (15, 50))
    assert out["capacity_at_pressure"] == 1000
    assert out["contract_20_s"] == 15 and out["contract_50_s"] == 30
    assert out["recover_90_s"] == 25


# -- aggregation --------------------------------------------------------------
def _doc(policy, seed, goodput, controller="rule_based", r429=0.0, campaign="c", mode="sim"):
    return {
        "metadata": {"policy": policy, "scenario": "s", "workload_seed": seed, "policy_seed": 10_000 + seed,
                     "run_id": f"{policy}-{seed}", "controller": controller, "campaign": campaign, "mode": mode},
        "effective_slo_goodput": goodput,
        "provider_429_rate_forwarded": r429,
    }


def test_aggregate_uses_sample_sd_over_runs() -> None:
    rows = [_doc("p", s, g) for s, g in [(1, 0.5), (2, 0.7), (3, 0.9)]]
    agg = aggregate(rows)
    m = agg["s"]["p"]["metrics"]["effective_slo_goodput"]
    assert m["mean"] == pytest.approx(0.7)
    assert m["sd"] == pytest.approx(stdev([0.5, 0.7, 0.9]))
    assert agg["s"]["p"]["n_runs"] == 3


def test_regret_vs_best_static_respects_429_cap() -> None:
    rows = [
        _doc("static_c0", 1, 0.4, controller="static"),
        _doc("static_cmax", 1, 0.9, controller="static", r429=0.05),
        _doc("rule", 1, 0.6),
    ]
    add_regret(rows, grid=[])
    rule = rows[2]
    assert rule["regret_vs_best_static"] == pytest.approx(-0.2)
    assert rule["regret_vs_best_static_unconstrained"] == pytest.approx(0.3)


def test_load_runs_refuses_mixed_campaigns(tmp_path) -> None:
    d = tmp_path / "sim" / "c1" / "s" / "p" / "seed_1"
    d.mkdir(parents=True)
    (d / "summary.json").write_text(json.dumps(_doc("p", 1, 0.5, campaign="other")))
    with pytest.raises(SystemExit):
        load_runs("sim", "c1", root=tmp_path)


def test_win_rules() -> None:
    assert _eval_rule("candidate <= reference * 0.8", 79, 100)
    assert not _eval_rule("candidate <= reference * 0.8", 81, 100)
    assert _eval_rule("candidate >= reference - 0.02", 0.69, 0.70)
    assert _eval_rule("candidate == 0", 0, 5)
    with pytest.raises(ValueError):
        _eval_rule("candidate <= __import__('os')", 1, 1)


# -- AWS guardrails -----------------------------------------------------------
def test_target_must_be_us_east_1_cris_profile() -> None:
    aws.check_target({"bedrock_region": "us-east-1", "model_id": "us.amazon.nova-micro-v1:0"})
    with pytest.raises(SystemExit):
        aws.check_target({"bedrock_region": "us-east-1", "model_id": "amazon.nova-micro-v1:0"})
    with pytest.raises(SystemExit):
        aws.check_target({"bedrock_region": "us-east-2", "model_id": "us.amazon.nova-micro-v1:0"})


def test_preflight_without_execute_calls_nothing(capsys) -> None:
    def boom(*a, **k):
        raise AssertionError("must not run")

    res = aws.run_preflight(execute=False, runner=boom)
    assert res.status == "not_run"
    out = capsys.readouterr().out
    assert "aws bedrock-runtime converse --region us-east-1 --model-id us.amazon.nova-micro-v1:0" in out


def _fake_runner(smoke_stderr: str | None, calls: list):
    def run(argv, **kw):
        calls.append(argv)
        if "converse" in argv and smoke_stderr is not None:
            return SimpleNamespace(returncode=254, stdout="", stderr=smoke_stderr)
        if "get-inference-profile" in argv:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"inferenceProfileId": "us.amazon.nova-micro-v1:0"}), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    return run


def test_daily_quota_aborts_without_retry(tmp_path) -> None:
    calls: list = []
    msg = "An error occurred (ThrottlingException) when calling the Converse operation: Too many tokens per day, please wait"
    out = tmp_path / "preflight.json"
    with pytest.raises(aws.QuotaBlocked):
        aws.run_preflight(execute=True, runner=_fake_runner(msg, calls), out=out)
    assert sum(1 for c in calls if "converse" in c) == 1  # never retried
    assert not any("service-quotas" in c for c in calls)  # stopped right there
    doc = json.loads(out.read_text())
    assert doc["status"] == "quota_blocked"
    assert doc["steps"]["smoke_converse"]["error_class"] == "quota_blocked"


def test_preflight_ok_is_recorded(tmp_path) -> None:
    calls: list = []
    out = tmp_path / "preflight.json"
    res = aws.run_preflight(execute=True, runner=_fake_runner(None, calls), out=out)
    assert res.status == "ok"
    assert aws.require_fresh_preflight(aws.aws_config(), out)["status"] == "ok"


def test_stale_or_failed_preflight_refused(tmp_path) -> None:
    cfg = aws.aws_config()
    p = tmp_path / "pf.json"
    with pytest.raises(SystemExit):
        aws.require_fresh_preflight(cfg, p)
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    p.write_text(json.dumps({"status": "ok", "checked_at": old, "region": "us-east-1", "model_id": "us.amazon.nova-micro-v1:0"}))
    with pytest.raises(SystemExit):
        aws.require_fresh_preflight(cfg, p)
    p.write_text(json.dumps({"status": "quota_blocked", "checked_at": datetime.now(timezone.utc).isoformat(),
                             "region": "us-east-1", "model_id": "us.amazon.nova-micro-v1:0"}))
    with pytest.raises(SystemExit):
        aws.require_fresh_preflight(cfg, p)


def test_classify_errors() -> None:
    assert aws.classify_error("ThrottlingException: Too many tokens per day") == "quota_blocked"
    assert aws.classify_error("ThrottlingException: Too many requests") == "throttled"
    assert aws.classify_error("AccessDeniedException") == "access_denied"


def test_plan_targets_us_east_1_and_executes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no subprocess")))
    monkeypatch.setattr(subprocess, "check_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no subprocess")))
    steps = aws.plan(["aws_smoke"], ["safe_contextual_bandit"], [1], campaign="t")
    s = steps[0]
    assert "-var=admission_policy=bandit-slo" in s["deploy"]
    assert "-var=bedrock_region=us-east-1" in s["deploy"]
    assert "-var=platform_tpm_budget=100000" in s["deploy"]
    assert s["tokens"]["total_upper"] < 50_000
    for bg in aws.plan(["provider_contraction"], ["rule_based_adaptive"], [1], campaign="t")[0]["background"]:
        assert bg[bg.index("--region") + 1] == "us-east-1"
        assert bg[bg.index("--model") + 1] == "us.amazon.nova-micro-v1:0"


def test_static_policies_deploy_fixed_budget() -> None:
    s = aws.plan(["aws_smoke"], ["static_cmax"], [1], campaign="t")[0]
    assert "-var=admission_policy=slo-aware" in s["deploy"]
    assert "-var=platform_tpm_budget=2000000" in s["deploy"]
    assert s["reset"] is None


def test_execute_refuses_without_preflight(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(aws, "PREFLIGHT_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(subprocess, "check_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no subprocess")))
    steps = aws.plan(["aws_smoke"], ["rule_based_adaptive"], [1], campaign="t")
    with pytest.raises(SystemExit, match="no preflight record"):
        aws.execute_plan(steps, campaign="t")


def test_execute_refuses_over_token_budget(monkeypatch, tmp_path) -> None:
    out = tmp_path / "pf.json"
    aws.run_preflight(execute=True, runner=_fake_runner(None, []), out=out)
    monkeypatch.setattr(aws, "PREFLIGHT_FILE", out)
    steps = aws.plan(["aws_smoke"], ["rule_based_adaptive"], [1], campaign="t")
    steps[0]["tokens"]["total_upper"] = 10**12
    with pytest.raises(SystemExit, match="max_tokens_per_run"):
        aws.execute_plan(steps, campaign="t")
