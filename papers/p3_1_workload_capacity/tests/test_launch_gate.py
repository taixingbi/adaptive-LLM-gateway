"""Launch-gate logic (infra/scheduler/launch_gate.py): pure functions only, no AWS."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("launch_gate", ROOT / "infra/scheduler/launch_gate.py")
lg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lg)

RESCHED = {str(i): 1797843600.0 + 1200 * k for k, i in enumerate(range(60, 72))} | {"58": 1797913200.0, "59": 1797914400.0}
PLAN = {"design_hash": "h", "n_sessions_total": 72, "a4_ec2_counted_h": 48, "infra_reserve_usd": 0.5,
        "run_end_ts": 1797920000.0,
        "ec2": {"usd_per_hour": 0.145, "ipv4_usd_per_hour": 0.005, "ebs_gb": 30, "ebs_usd_per_gb_month": 0.08},
        "caps": {"cost_usd_total": 45.0, "requests_total": 400000, "tokens_per_utc_day": 120000000},
        "quota": {"cross_model_tokens_per_day": 150000000, "headroom_tokens": 20000000},
        "remaining_worst": {"requests": 17525, "usd": 3.2, "tokens": 44.6e6,
                            "tokens_by_utc_day": {"2026-12-21": 37.0e6, "2026-12-22": 7.6e6}}}
LEDGER = {"requests": 119006, "bedrock_usd": 15.18, "cloudwatch_usd": 0.02,
          "by_utc_day": {"2026-12-15": 92.9e6, "2026-12-16": 24.8e6}}
NOW = 1797843600.0 - 3300  # Mon 03:05 ET


def sessions(n_done=58, extra=()):
    rows = [{"index": i, "status": "completed"} for i in range(n_done)]
    rows.append({"index": 58, "status": "blocked"})
    return rows + list(extra)


def appr(**kw):
    a = {"approved": True, "scope": ["campaign"], "amendment_A4": {"approved": True}, "reschedule_sha256": "r",
         "design_hash": "h", "budget_usd": 45, "launch_window_ts": {"from": NOW - 600, "until": NOW + 2400}}
    return a | kw


def obs(**kw):
    x = {"account": lg.ACCOUNT, "approval": appr(), "ledger": LEDGER, "sessions": sessions(), "reschedule": RESCHED,
         "reschedule_sha256": "r", "plan": PLAN, "account_invocations_3h": 0.0, "other_models_active": [],
         "account_24h_tokens": 0.0, "applied_cross_model": 150000000.0, "markers": [],
         "instance": {"State": {"Name": "stopped"}, "IamInstanceProfile": {"Arn": "arn:aws:iam::1:instance-profile/slc-capacity-ec2-client"},
                      "Tags": [{"Key": "Project", "Value": "p3-1-workload-capacity"}]}}
    return x | kw


def test_all_gates_pass_on_the_planned_state():
    r = lg.evaluate(obs(), NOW, dry_run=False)
    assert r["passed"], r["gates"]
    assert r["budget_projection"]["projected_total_usd"] < 45


def test_budget_projection_counts_48h_ec2_future_ec2_reserve_and_worst_case():
    p = lg.budget_projection(LEDGER, PLAN, NOW)
    rate = 0.145 + 0.005 + 30 * 0.08 / 730
    assert abs(p["used_usd"] - (15.2 + 48 * rate)) < 1e-3
    assert abs(p["ec2_to_come_usd"] - (PLAN["run_end_ts"] - NOW) / 3600 * rate) < 1e-3
    assert abs(p["projected_total_usd"] - (p["used_usd"] + p["ec2_to_come_usd"] + 0.5 + 3.2)) < 2e-3


def test_budget_gate_fails_when_cap_would_be_exceeded():
    r = lg.evaluate(obs(ledger=LEDGER | {"bedrock_usd": 34.0}), NOW, dry_run=False)
    assert not r["passed"] and r["gates"]["budget"]


def test_quiet_gate_fails_on_any_recent_bedrock_traffic():
    assert not lg.evaluate(obs(account_invocations_3h=3.0), NOW, False)["passed"]
    assert not lg.evaluate(obs(other_models_active=["amazon.nova-pro-v1:0"]), NOW, False)["passed"]


def test_quota_gate_uses_headroom_and_largest_remaining_day():
    assert lg.gate_quota(150e6, 92.0e6, PLAN) == []          # 92 + 37 = 129 <= 130
    assert lg.gate_quota(150e6, 94.0e6, PLAN)                  # 131 > 130
    assert lg.gate_quota(200e6, 0.0, PLAN)                     # quota changed


def test_window_gate_refuses_late_firing_but_dry_run_ignores_window():
    late = NOW + 3600
    assert not lg.evaluate(obs(), late, dry_run=False)["passed"]
    assert lg.evaluate(obs(), late, dry_run=True)["gates"]["window"] == []


def test_duplicate_launch_refused_by_markers_and_instance_state():
    r = lg.evaluate(obs(markers=["control/launch.lock"]), NOW, False)
    assert not r["passed"] and r["gates"]["campaign_state"]
    assert lg.evaluate(obs(markers=["control/launch.lock"]), NOW, True)["passed"]   # dry run ignores its own lock
    assert not lg.evaluate(obs(markers=["status/campaign_done.json"]), NOW, True)["passed"]
    assert not lg.evaluate(obs(instance=obs()["instance"] | {"State": {"Name": "running"}}), NOW, False)["passed"]


def test_campaign_state_refuses_if_a_rescheduled_session_already_ran():
    extra = [{"index": 60, "status": "completed", "rescheduled": True}]
    assert lg.pending_sessions(sessions(extra=extra), RESCHED) == [58, 59] + list(range(61, 72))
    assert not lg.evaluate(obs(sessions=sessions(extra=extra)), NOW, False)["passed"]


def test_original_blocked_record_does_not_count_as_done():
    assert lg.pending_sessions(sessions(), RESCHED) == [58, 59] + list(range(60, 72))


def test_approval_gate():
    assert lg.gate_approval(appr(), "r", "h") == []
    assert lg.gate_approval(appr(approved=False), "r", "h")
    assert lg.gate_approval(appr(), "other", "h")
    assert lg.gate_approval(appr(amendment_A4={}), "r", "h")
    assert lg.gate_account("123") and not lg.gate_account(lg.ACCOUNT)


def test_real_state_files_pass_offline_gates():
    st = ROOT / "infra/scheduler/state"
    if not (st / "launch_plan.json").exists():
        return
    runs = ROOT / "experiments/runs/p3_1"
    plan = json.loads((st / "launch_plan.json").read_text())
    a = json.loads((st / "approval.json").read_text())
    rraw = (runs / "reschedule.json").read_bytes()
    rows = [json.loads(x) for x in (runs / "sessions.jsonl").read_text().splitlines() if x.strip()]
    if any(r.get("rescheduled") for r in rows):   # campaign already resumed (e.g. a reboot mid-run): pre-launch state is gone
        return
    assert lg.gate_approval(a, lg.sha256(rraw), plan["design_hash"]) == []
    assert lg.gate_campaign_state(rows, json.loads(rraw)["start_ts"], plan["n_sessions_total"], []) == []
    probs, proj = lg.gate_budget(json.loads((runs / "ledger.json").read_text()), plan, a["launch_window_ts"]["from"])
    assert probs == [] and proj["projected_total_usd"] < 45
