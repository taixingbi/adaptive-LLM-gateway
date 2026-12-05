# Safe capacity learning (extension study)

This study asks whether a **safe contextual bandit** can choose the
gateway's global forwarding budget Ĉ better than the original **rule-based
multiplicative increase/decrease controller**. It runs on the same platform
and setup as the IEEE BigData 2026 paper.

| Document | What it covers |
|---|---|
| [EXPERIMENT_PLAN.md](EXPERIMENT_PLAN.md) | hypothesis, arms, workloads, seeds, pre-declared reward and win criteria |
| [RUNBOOK.md](RUNBOOK.md) | exact commands: tests → dry run → AWS preflight → smoke → matrix |
| [RESULTS_SCHEMA.md](RESULTS_SCHEMA.md) | files, fields and metric definitions |
| [SAFETY.md](SAFETY.md) | controller safety rules and AWS cost and quota guardrails |
| [docs/RESERVATION_RESEARCH_PLAN.md](docs/RESERVATION_RESEARCH_PLAN.md) | next phase: hidden token-reservation pressure (E0–E5, staged) |
| [docs/RESERVATION_EXPERIMENT_PROTOCOL.md](docs/RESERVATION_EXPERIMENT_PROTOCOL.md) | E0 readiness and E1 protocol |
| [docs/AWS_QUOTA_SEMANTICS.md](docs/AWS_QUOTA_SEMANTICS.md) | what AWS documents about reservation and burndown vs what is unknown |
| [docs/OBSERVABILITY_ABLATION.md](docs/OBSERVABILITY_ABLATION.md) | E3/E4 design (Stage D) |
| [docs/E0_READINESS_REPORT.md](docs/E0_READINESS_REPORT.md) | E0 results, verified quotas/pricing, revised E1 and E1-L feasibility |
| [docs/OVERNIGHT_RESEARCH_REPORT.md](docs/OVERNIGHT_RESEARCH_REPORT.md) | overnight run 2026-12-05: blocked on Bedrock invoke permission; pipeline + simulation studies |
| [docs/E0_1_QUOTA_AND_CALIBRATION.md](docs/E0_1_QUOTA_AND_CALIBRATION.md) | E0.1 quota investigation, prepared calibration, E1-L timing sweep, confounders |

## Where the code lives

Shared platform code is changed in place. It is not copied here.

| Path | What it is |
|---|---|
| `gateway/app/capacity/` | controllers (static, rule-based, LinUCB bandit), safety shield, reward and window stats. The live gateway and the simulator share it. |
| `gateway/app/learned_capacity.py`, `gateway/app/admission/bandit_slo.py` | the `bandit-slo` policy in the live gateway |
| `loadgen/locustfile.py` | optional segment schedules; existing experiments behave as before |
| `papers/safe_capacity_learning/slc/` | workloads, simulator, runners, metrics, aggregation, plots, AWS preflight and plan |

## Status (2026-12-04)

- Implementation, tests and the simulator dry run are done.
- No real Bedrock run has been made for this study.
- Simulator numbers validate the pipeline only and are not results.
