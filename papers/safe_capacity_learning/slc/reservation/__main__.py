"""E1 CLI. Run from papers/safe_capacity_learning with the repo venv.

  python -m slc.reservation feasibility [--rpm 4000 --tpm 8000000]
  python -m slc.reservation plan [--rpm 4000]
  python -m slc.reservation dry-run
  python -m slc.reservation e0                 # prints E0 commands
  python -m slc.reservation e0 --execute       # real AWS (after approval)
  python -m slc.reservation smoke --campaign e1-smoke [--execute]
  python -m slc.reservation run --campaign e1-main [--execute]
"""

from __future__ import annotations

import argparse
import json

import slc  # noqa: F401
from slc.reservation import runner
from slc.reservation.quota import feasibility_table


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="slc.reservation")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("feasibility", "plan"):
        p = sub.add_parser(name)
        p.add_argument("--rpm", type=float, default=None, help="RPM quota (default: config)")
        p.add_argument("--tpm", type=float, default=None, help="TPM quota (default: config)")
    d = sub.add_parser("dry-run")
    d.add_argument("--campaign", default="dry-run")
    d.add_argument("--rpm", type=float, default=4000.0, help="assumed RPM quota for the synthetic sweep")
    e0 = sub.add_parser("e0")
    e0.add_argument("--execute", action="store_true")
    ss = sub.add_parser("stream-smoke")
    ss.add_argument("--execute", action="store_true")
    for name in ("smoke", "run", "calibrate"):
        p = sub.add_parser(name)
        p.add_argument("--campaign", required=True)
        p.add_argument("--execute", action="store_true")
        p.add_argument("--region", default=None, help="Bedrock source region (default: config)")
    on = sub.add_parser("overnight", help="resumable S1->S2->S3->ladder->formal chain (ledger-guarded)")
    on.add_argument("--execute", action="store_true")
    sub.add_parser("sim-studies", help="E1-L simulation robustness/power studies (SIMULATION)")
    qc = sub.add_parser("quota-check", help="read-only applied-quota reading; records and assesses")
    qc.add_argument("--region", default=None)
    qc.add_argument("--profile", default=None)
    a = ap.parse_args(argv)
    cfg = runner.load_config()
    q = cfg["quota_assumptions"]
    if a.cmd == "feasibility":
        tpm, rpm = a.tpm or q["tpm"], a.rpm or q["rpm"]
        print(f"quota TPM={tpm:,.0f} RPM={rpm:,.0f} (verified={q['verified']}); pricing verified={cfg['pricing_assumptions']['verified']}")
        for r in feasibility_table(cfg, quota_tpm=tpm, quota_rpm=rpm):
            print(f"{r['label']:18s} rpm={r['rpm']:7.0f} reserved/Q={r['reserved_to_quota']:5.2f} consumed/Q={r['consumed_to_quota']:5.2f} "
                  f"outstanding-gap/Q={r['outstanding_gap_to_quota']:.4f} {r['regime']:22s} run≈${r['run_cost_usd']:.3f}")
        return 0
    if a.cmd == "plan":
        rpm = a.rpm or q["rpm"]
        runs = runner.plan_e1(cfg, quota_rpm=rpm)
        print(json.dumps(runner.plan_totals(cfg, runs), indent=2))
        issues = runner.check_plan(cfg, runs, tokens_per_day=q["tokens_per_day"])
        print("guardrail issues:" if issues else "guardrails: OK")
        for i in issues:
            print("  " + i)
        for r in runs[:8]:
            print(f"  #{r.order} rep{r.rep} {r.sweep}/{r.level} {r.treatment} (max_tokens={r.max_tokens}) ~{r.est_requests:.0f} req ${r.est_cost_usd:.3f}")
        print(f"  ... {len(runs)} runs in block-randomized order")
        return 0
    if a.cmd == "dry-run":
        res = runner.dry_run(cfg, quota_rpm=a.rpm, campaign=a.campaign)
        for qm, r in res.items():
            print(f"[SYNTHETIC {qm:8s}] {r['conclusion']['label']}  sensitive={r['conclusion'].get('sensitive_levels')}")
            print(f"   summaries: {r['summaries']}")
        return 0
    if a.cmd == "e0":
        from slc.reservation.readiness import run_e0

        rec = run_e0(cfg["target"]["region"], cfg["target"]["model_id"], execute=a.execute)
        if a.execute:
            print(json.dumps({"status": rec["status"], "findings": rec.get("findings")}, indent=2, default=str))
        return 0
    if a.cmd == "stream-smoke":
        if not a.execute:
            print("stream-smoke: one ConverseStream call with maxTokens 16 (NOT executed; add --execute)")
            return 0
        from slc.reservation.readiness import stream_smoke

        stream_smoke(cfg["target"]["region"], cfg["target"]["model_id"])
        return 0
    if a.cmd == "overnight":
        from slc.reservation.ledger import Ledger

        L = Ledger()
        print(json.dumps({"totals": L.totals, "deadline": L.deadline().isoformat(), "blocker": L.state.get("blocker")}, indent=2, default=str))
        if not a.execute:
            print("NOT executed (add --execute; stages are ledger-guarded and resume from checkpoints).")
            return 0
        from slc.reservation.overnight import run_all

        print(json.dumps(run_all(), indent=2, default=str))
        return 0
    if a.cmd == "sim-studies":
        from slc.reservation.sim_studies import run_all as sims

        r = sims()
        print(json.dumps(r["power"], indent=2))
        return 0
    if a.cmd == "quota-check":
        from slc.reservation.quota_check import append_reading, assess, load_readings, read_quotas

        region = a.region or cfg["target"]["region"]
        r = read_quotas(region, profile=a.profile)
        append_reading(r)
        print(json.dumps({n: q.get("applied") for n, q in r["quotas"].items()}))
        print(json.dumps(assess(load_readings(), region), indent=2))
        return 0
    if a.cmd in ("smoke", "calibrate"):
        from slc.paths import RUNS_DIR
        from slc.reservation.calibration import calibration_plan, run_sequential, smoke_plan

        region = a.region or cfg["target"]["region"]
        plan = smoke_plan(cfg) if a.cmd == "smoke" else calibration_plan()
        out = RUNS_DIR / "reservation" / "aws" / a.campaign / a.cmd
        print(f"{a.cmd}: {len(plan)} sequential requests to {cfg['target']['model_id']} in {region}")
        run_sequential(plan, region=region, model_id=cfg["target"]["model_id"], cfg=cfg, out_dir=out,
                       long=a.cmd == "calibrate", execute=a.execute)
        return 0
    if a.cmd == "run":
        runner.run_e1(cfg, campaign=a.campaign, execute=a.execute)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
