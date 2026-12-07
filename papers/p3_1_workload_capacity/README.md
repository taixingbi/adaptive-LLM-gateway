# P3.1: workload-aware temporal capacity variability

Independent study following P3.0 (`../p3_temporal_variability`, results `7a01f97`, tag `results/p3-0-20261207`).
It asks whether temporal performance variability of a black-box LLM API (Amazon Bedrock, Nova Micro, us-east-1)
is amplified near the SLO capacity boundary, and whether input-heavy and output-heavy workloads differ in
temporal sensitivity (RQ1–RQ5, `docs/RESEARCH_PLAN.md`).

**Status:** prepared and pre-registered 2026-12-07. **Not run**: no P3.1 request has been sent. Waiting for owner
approval of the IAM role re-creation, the budget, the infeasibility fallback and traffic isolation (see the
approval request in `docs/BUDGET.md` and `docs/EXPERIMENT_PROTOCOL.md` §9).

| Read | For |
|---|---|
| `docs/RESEARCH_PLAN.md` | questions, design, P3.0 limitations and responses |
| `docs/PREREGISTRATION.md` | hypotheses, endpoints, decision rules, freeze rule, what will not be claimed |
| `docs/CAPACITY_CALIBRATION_PLAN.md` | A0 token calibration and the capacity sweep |
| `docs/EXPERIMENT_PROTOCOL.md` | client, timelines, isolation, monitoring, stopping rules, exact commands |
| `docs/BUDGET.md` | quotas, calibration and campaign costs, caps, timeline |
| `docs/RELATED_WORK.md` | additions to P3.0's review |

```
python -m pytest -q                   # 23 offline tests
python -m p31.budget                  # estimates
python -m p31.figures --synthetic     # labelled validation figures -> experiments/plots/synthetic/
```
