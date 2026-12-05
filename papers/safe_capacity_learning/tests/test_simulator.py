"""Simulator-level invariants: same workload across policies, no admission bypass."""

from __future__ import annotations

import json
from collections import defaultdict

import pytest

from slc import policies as pol
from slc.metadata import REQUIRED_METADATA
from slc.sim_runner import run_one
from slc.workloads import load_workload

from app.capacity.defaults import ACTION_MULTIPLIERS, C0_TPM, C_MAX_TPM, C_MIN_TPM  # noqa: E402

POLICIES = ["static_c0", "static_cmax", "rule_based_adaptive", "safe_contextual_bandit"]


@pytest.fixture(scope="module")
def runs(tmp_path_factory, short_workload_text):
    d = tmp_path_factory.mktemp("wl")
    wl_path = d / "test_short.yaml"
    wl_path.write_text(short_workload_text, encoding="utf-8")
    out = d / "runs"
    docs = {}
    for name in POLICIES:
        docs[name] = run_one(str(wl_path), pol.load_policy(name), 1, campaign="t", out_root=out)
    return wl_path, out, docs


def _read(out, policy, fname):
    path = out / "test_short" / policy / "seed_1" / fname
    if fname.endswith(".jsonl"):
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return path.read_text()


def test_identical_workload_across_policies(runs) -> None:
    _, out, docs = runs
    sigs = []
    for p in POLICIES:
        reqs = _read(out, p, "requests.jsonl")
        sigs.append([(round(r["arrival_ts"], 9), r["tenant_id"], r["input_tokens"]) for r in reqs])
    assert all(s == sigs[0] for s in sigs)
    assert len({docs[p]["metadata"]["workload_fingerprint"] for p in POLICIES}) == 1


def test_policy_seed_independent_of_workload_seed(runs) -> None:
    _, _, docs = runs
    m = docs["safe_contextual_bandit"]["metadata"]
    assert m["workload_seed"] == 1 and m["policy_seed"] != m["workload_seed"]


def test_run_metadata_complete(runs) -> None:
    _, out, docs = runs
    for p in POLICIES:
        meta = json.loads(_read(out, p, "metadata.json"))
        assert all(k in meta for k in REQUIRED_METADATA)
        assert meta["model_id"] == "us.amazon.nova-micro-v1:0"
        assert meta["aws_region"] == "us-east-2"
        assert meta["backend"] == "simulator"
        assert len(meta["git_commit"]) >= 7
    for fname in ("requests.jsonl", "controller.jsonl", "capacity_trace.csv", "phase_trace.csv", "summary.json"):
        assert (out / "test_short" / "rule_based_adaptive" / "seed_1" / fname).exists()


def test_adaptive_controllers_start_at_c0(runs) -> None:
    _, out, _ = runs
    for p in ("rule_based_adaptive", "safe_contextual_bandit"):
        decisions = _read(out, p, "controller.jsonl")
        assert decisions[0]["capacity_before"] == C0_TPM
        trace = _read(out, p, "capacity_trace.csv").splitlines()
        assert trace[1].startswith("0.0,100000")


def test_capacity_bounds_and_step_sizes(runs) -> None:
    _, out, _ = runs
    lo, hi = min(ACTION_MULTIPLIERS), max(ACTION_MULTIPLIERS)
    for p in ("rule_based_adaptive", "safe_contextual_bandit"):
        for d in _read(out, p, "controller.jsonl"):
            assert C_MIN_TPM <= d["capacity_after"] <= C_MAX_TPM
            ratio = d["capacity_after"] / d["capacity_before"]
            assert lo - 1e-9 <= ratio <= hi + 1e-9 or d["capacity_after"] in (C_MIN_TPM, C_MAX_TPM)


def test_provider_pressure_logged_and_acted_on(runs) -> None:
    _, out, docs = runs
    # Background 10-80 s overloads the hidden provider once its 60 s meter fills.
    reqs = _read(out, "static_cmax", "requests.jsonl")
    assert any(r["bedrock_429"] for r in reqs if 40 <= r["decision_ts"] < 90)
    assert not any(r["bedrock_429"] for r in reqs if r["decision_ts"] < 25)
    assert docs["static_cmax"]["provider_429_rate_forwarded"] > 0
    dec = _read(out, "rule_based_adaptive", "controller.jsonl")
    pressured = [d for d in dec if d["stats"]["r429"] > 0]
    assert pressured and all(d["action"] == "decrease" for d in pressured)
    bandit = _read(out, "safe_contextual_bandit", "controller.jsonl")
    for d in bandit:
        s = d["stats"]
        if s["rate_429"] > 0.01:
            assert d["applied_multiplier"] <= 0.7 + 1e-9
            assert d["capacity_after"] <= d["capacity_before"]


def test_shield_overrides_are_logged(runs) -> None:
    _, out, docs = runs
    dec = _read(out, "safe_contextual_bandit", "controller.jsonl")
    overrides = [d for d in dec if d["shield_override"]]
    assert docs["safe_contextual_bandit"]["shield_overrides"] == len(overrides)
    for d in overrides:
        assert d["shield_reason"] and d["proposed_multiplier"] is not None or d["source"] == "failsafe"


def test_reward_components_logged_every_decision(runs) -> None:
    _, out, _ = runs
    for d in _read(out, "safe_contextual_bandit", "controller.jsonl"):
        if d["stats"]["offered"]:
            r = d["reward"]
            for k in ("effective_slo_goodput", "provider_429_rate", "provider_5xx_rate", "slo_violation_rate",
                      "normalized_p99_ttft", "reject_rate", "total"):
                assert k in r


@pytest.mark.parametrize("policy", POLICIES)
def test_no_tenant_quota_bypass(runs, policy) -> None:
    _, out, _ = runs
    wl = load_workload(runs[0], seed=1)
    limits = {p["tenant_id"]: p["tpm_limit"] for p in wl.profiles}
    used = defaultdict(int)
    for r in _read(out, policy, "requests.jsonl"):
        if r["decision"] == "ADMIT":
            used[(r["tenant_id"], int(r["decision_ts"] // 60))] += r["estimated_tokens"]
    for (tenant, _), tokens in used.items():
        assert tokens <= limits[tenant], (policy, tenant, tokens)


@pytest.mark.parametrize("policy", POLICIES)
def test_no_concurrency_bypass(runs, policy) -> None:
    _, out, _ = runs
    wl = load_workload(runs[0], seed=1)
    cap = {p["tenant_id"]: p["max_concurrency"] for p in wl.profiles}
    events = defaultdict(list)
    for r in _read(out, policy, "requests.jsonl"):
        if r["decision"] == "ADMIT":
            events[r["tenant_id"]].append((r["decision_ts"], 1))
            events[r["tenant_id"]].append((r["finish_ts"], -1))
    for tenant, ev in events.items():
        level = 0
        for _, delta in sorted(ev, key=lambda x: (x[0], x[1])):
            level += delta
            assert level <= cap[tenant], (policy, tenant)


def test_static_arms_never_move(runs) -> None:
    _, out, _ = runs
    for p, budget in (("static_c0", 100_000), ("static_cmax", 2_000_000)):
        for d in _read(out, p, "controller.jsonl"):
            assert d["capacity_after"] == budget


def test_zero_safety_violations(runs) -> None:
    _, _, docs = runs
    assert all(docs[p]["safety_violations"] == 0 for p in POLICIES)


def test_victim_metrics_exclude_victim(runs) -> None:
    _, out, docs = runs
    doc = docs["rule_based_adaptive"]
    assert "non_victim" in doc
    reqs = _read(out, "rule_based_adaptive", "requests.jsonl")
    assert doc["non_victim"]["requests"] == sum(1 for r in reqs if r["tenant_id"] != "tenant-007")
