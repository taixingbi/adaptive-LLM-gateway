"""CLI. Run from papers/safe_capacity_learning with the repo venv:

  ../../.venv/bin/python -m slc sim --campaign sim-dev
  ../../.venv/bin/python -m slc summarize --mode sim --campaign sim-dev
  ../../.venv/bin/python -m slc plots --mode sim --campaign sim-dev
  ../../.venv/bin/python -m slc dry-run
  ../../.venv/bin/python -m slc aws-preflight            # prints commands only
  ../../.venv/bin/python -m slc aws-plan --workloads aws_smoke --policies rule_based_adaptive --seeds 1
  ../../.venv/bin/python -m slc aws-run ... --execute    # real Bedrock; guarded
"""

from __future__ import annotations

import argparse
import sys

import slc  # noqa: F401
from slc.policies import PRIMARY_POLICIES

CORE_WORKLOADS = ("load_sweep", "token_burst", "noisy_neighbor", "provider_contraction")
NEW_WORKLOADS = ("multi_phase_nonstationary", "stochastic_nonstationary")
OPTIONAL_WORKLOADS = ("mixed_shock",)
ALL_WORKLOADS = CORE_WORKLOADS + NEW_WORKLOADS + OPTIONAL_WORKLOADS


def _seeds(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        if "-" in part:
            lo, hi = part.split("-")
            out.extend(range(int(lo), int(hi) + 1))
        elif part:
            out.append(int(part))
    return out


def _csv(text: str) -> list[str]:
    return [p for p in text.split(",") if p]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="slc")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sim = sub.add_parser("sim", help="run the matrix in the offline simulator")
    sim.add_argument("--workloads", type=_csv, default=list(ALL_WORKLOADS))
    sim.add_argument("--policies", type=_csv, default=list(PRIMARY_POLICIES) + ["safe_contextual_bandit_warm"])
    sim.add_argument("--seeds", type=_seeds, default=_seeds("1-5"))
    sim.add_argument("--campaign", default="sim-dev")
    sim.add_argument("--static-grid", action="store_true", help="also run static budgets for regret")

    for name in ("summarize", "plots"):
        p = sub.add_parser(name)
        p.add_argument("--mode", choices=["sim", "aws"], default="sim")
        p.add_argument("--campaign", default="sim-dev")
        if name == "plots":
            p.add_argument("--seed", type=int, default=1)

    dry = sub.add_parser("dry-run", help="sim matrix + summaries + plots + AWS plan (no AWS calls)")
    dry.add_argument("--campaign", default="dry-run")
    dry.add_argument("--seeds", type=_seeds, default=_seeds("1-5"))

    pre = sub.add_parser("aws-preflight")
    pre.add_argument("--execute", action="store_true", help="actually call AWS (identity, profile, one smoke call, quotas)")

    for name in ("aws-plan", "aws-run"):
        p = sub.add_parser(name)
        p.add_argument("--workloads", type=_csv, required=True)
        p.add_argument("--policies", type=_csv, required=True)
        p.add_argument("--seeds", type=_seeds, required=True)
        p.add_argument("--campaign", required=True)
        if name == "aws-run":
            p.add_argument("--execute", action="store_true", help="required to touch AWS")

    args = ap.parse_args(argv)

    if args.cmd == "sim":
        from slc.sim_runner import run_matrix

        run_matrix(args.workloads, args.policies, args.seeds, campaign=args.campaign, static_grid=args.static_grid)
        return 0
    if args.cmd == "summarize":
        from slc.aggregate import summarize_campaign

        _, v, files = summarize_campaign(args.mode, args.campaign)
        for f in files:
            print(f)
        for scenario, block in v.items():
            print(f"{scenario:28s} {block['verdict']}")
        return 0
    if args.cmd == "plots":
        from slc.plots import plot_campaign

        for f in plot_campaign(args.mode, args.campaign, seed=args.seed):
            print(f)
        return 0
    if args.cmd == "dry-run":
        from slc.aggregate import summarize_campaign
        from slc.aws import plan, print_plan, run_preflight
        from slc.plots import plot_campaign
        from slc.sim_runner import run_matrix

        run_matrix(
            list(ALL_WORKLOADS),
            list(PRIMARY_POLICIES) + ["safe_contextual_bandit_warm"],
            args.seeds,
            campaign=args.campaign,
            static_grid=True,
        )
        _, v, files = summarize_campaign("sim", args.campaign)
        plots = plot_campaign("sim", args.campaign)
        print("\n== summaries ==")
        for f in files + plots:
            print(f)
        print("\n== simulator verdicts (pipeline check, not results) ==")
        for scenario, block in v.items():
            print(f"{scenario:28s} {block['verdict']}")
        print("\n== AWS preflight (not executed) ==")
        run_preflight(execute=False)
        print("\n== First AWS smoke experiment (not executed) ==")
        print_plan(plan(["aws_smoke"], ["rule_based_adaptive"], [1], campaign="aws-smoke"))
        return 0
    if args.cmd == "aws-preflight":
        from slc.aws import run_preflight

        res = run_preflight(execute=args.execute)
        if args.execute:
            print(f"preflight status: {res.status}")
            return 0 if res.status == "ok" else 2
        return 0
    if args.cmd in {"aws-plan", "aws-run"}:
        from slc.aws import execute_plan, plan, print_plan

        steps = plan(args.workloads, args.policies, args.seeds, campaign=args.campaign)
        print_plan(steps)
        if args.cmd == "aws-run":
            if not args.execute:
                print("\nNot executed: pass --execute to run against real Bedrock.", file=sys.stderr)
                return 1
            execute_plan(steps, campaign=args.campaign)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
