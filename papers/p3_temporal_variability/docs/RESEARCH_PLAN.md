# Research plan: Temporal Variability in Black-Box LLM Serving: Implications for Performance Benchmarking

Independent study, started 2026-12-06. It is separate from `papers/safe_capacity_learning`: it reuses that study's validated client code in place and its findings as background, and changes nothing there.

## Motivation

The same LLM workload, sent with the same client, configuration and quotas, may perform differently at different times. If so, a benchmark run on Monday morning and one run on Monday night can disagree for reasons that have nothing to do with the system under test. That would produce false regressions, or reversed rankings, in CI pipelines and published comparisons.

Managed services such as Amazon Bedrock route requests across shared, geographically bounded capacity pools with periodically refreshed state (SOSP 2026; see `RELATED_WORK.md`). That makes the effect *plausible*; it does not establish it. Several things are treated as hypotheses only, never as assumptions or explanations:
- that night-time traffic is lower;
- that AWS scheduling causes any variation found;
- that any variation recurs daily.

## Research questions

| RQ | Question | Stage |
|---|---|---|
| RQ1 | Does the performance of an identical workload vary significantly over time? | P3.0, then P3.1 |
| RQ2 | Does observable SLO-constrained serving capacity vary even though quotas are unchanged? | P3.0 (one fixed rate), then P3.2 (capacity sweeps) |
| RQ3 | Can temporal variability cause false performance-regression detection or reversed benchmark rankings? | P3.0 (A/A analysis), then P3.3 |
| RQ4 | Can contemporaneous baseline probes improve benchmark reproducibility? | P3.0 (detector C2), then P3.4 |

## Stages

| Stage | Design | Status |
|---|---|---|
| **P3.0** 24 h pilot | 48 windows of 30 min. Each: 5-min baseline probe at 0.2 RPS, 5-min fixed load at 0.8 RPS, 20-min cooldown. Nova Micro, us-east-1, EC2 client. Pre-registered (`PREREGISTRATION.md`) | **Prepared. Waiting for approval and blockers B1–B3** |
| P3.1 Longitudinal | The same window protocol for 7–14 days, covering weekdays and the weekend. Tests whether any pattern recurs, using day-blocked analyses and the ACF at 24 h and 168 h | Prepared as a design only. Needs its own budget: about 14,400 requests and 20–29M tokens per day, about $1.3–2.5 per day of inference + about $1 per day of EC2 |
| P3.2 Temporal capacity | At predetermined times (for example every 4 h), a bounded ascending load sweep stopping at the first SLO violation, giving SLO-constrained sustainable throughput over time. It needs a different budget model: about 300M tokens per sweep-day at 16 RPS. Constrained by the 150M/day cross-model quota, so it needs a quota increase request (owner action) or a much shorter sweep | Not started; feasibility note only |
| P3.3 Benchmark reproducibility | Two configurations (for example max_tokens 128 vs 10,000, which differ by about 37 ms TTFT in capacity phase 2, a known true effect) benchmarked sequentially vs randomized and time-blocked (RMIT-style interleaving). Measures the rate of false and reversed conclusions | Not started |
| P3.4 Time-aware benchmarking | Develop baseline-calibrated and change-point-based detectors. Evaluate false-regression rate and power on P3.1/P3.3 data with injected regressions | Not started |

No stage after P3.0 runs automatically; each needs its own approval.

## Scope rules

- No RL or bandit training.
- No change to the adaptive admission controller.
- No shared gateway deployment.
- Personal research account only.
- No quota increases (P3.2's need is noted, not acted on).
- No intentional quota overshoot.
- No large simultaneous bursts.

## Decision after P3.0

A short paper is recommended only if P3.0 shows **both**:
1. temporal variation larger than sampling noise (RQ1 rejects, with a non-trivial ICC);
2. a materially inflated A/A false-flag rate (RQ3).

Otherwise the honest result, "a light Nova Micro workload was stable over 24 h", still decides whether P3.1 is worth running, and is reported as such.
