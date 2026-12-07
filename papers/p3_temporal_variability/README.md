# P3: Temporal Variability in Black-Box LLM Serving: Implications for Performance Benchmarking

An independent measurement study. Does an identical LLM workload (Amazon Bedrock, Nova Micro) perform differently at different times, enough to produce false benchmark regressions? And does a contemporaneous low-load baseline probe correct for it?

**Status:** P3.0 (24-hour pilot) **completed** 2026-12-06 09:30 → 2026-12-07 09:12 ET: 48/48 windows, 14,576 requests, 0 errors, about $2.40. Results, deviations and the paper recommendation are in `docs/P3_0_REPORT.md`. P3.1–P3.4 are prepared and not approved.

## Layout

| Path | Contents |
|---|---|
| `docs/RESEARCH_PLAN.md` | Motivation, RQ1–RQ4, stages P3.0–P3.4, scope rules, the decision rule after P3.0 |
| `docs/PREREGISTRATION.md` | Hypotheses, endpoints, detectors N1–N3 and C1–C2, freeze rules, amendments |
| `docs/EXPERIMENT_PROTOCOL.md` | Fixed configuration, window timeline, recorded fields, safety gates, exact commands |
| `docs/BUDGET.md` | Worst-case and expected cost, tokens and requests against the proposed caps |
| `docs/RELATED_WORK.md` | Managed LLM serving, LLM-API variability, cloud variability, regression detection |
| `docs/P3_0_REPORT.md` | Preparation record now; results after the campaign |
| `configs/p3_0_24h.yaml` | Frozen pilot configuration and approval block (**not approved**) |
| `p3/` | `workload`, `budget`, `window` (one window per process), `runner` (gated, resumable), `analysis`, `figures`, `synth` |
| `scripts/ec2_setup.sh` | EC2 client setup; refuses without explicit approvals |
| `tests/test_p3.py` | 23 regression tests (gate, schedule, missed windows, budget guard, dispatcher cap, statistics, A/A detectors, figures) |
| `experiments/runs/`, `experiments/plots/` | Raw data (git-ignored) and figures. `plots/synthetic/` holds validation figures only, labelled SYNTHETIC |

## Reuse

The validated Bedrock streaming client (`slc.reservation.client`), prompt family and host instrumentation come from `../safe_capacity_learning`. They are imported in place through `p3/paths.py`, and nothing there is modified.

## Quick start (offline)

```bash
cd papers/p3_temporal_variability
python -m pytest -q
python -m p3.budget
python -m p3.figures --synthetic
```
