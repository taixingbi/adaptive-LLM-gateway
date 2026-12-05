# E3 / E4 — observability ablation and controller comparison (Stage D design)

**Status:** design only. Nothing here runs until E1 has been evaluated and E2
shows a measurable hidden-reservation effect. If E2 shows none, E3 and E4
are not run, and that is reported.

## Information settings

| Setting | Features | Availability rule |
|---|---|---|
| **O1 gateway-only** | Own offered demand, own estimated reservations (input + max_tokens), own consumption (usage metadata), TTFT, queue delay, provider 429/5xx, own request history. | Available the moment the gateway observes it. |
| **O2 CloudWatch-aware** | O1, plus AWS/Bedrock aggregates: EstimatedTPMQuotaUsage, InputTokenCount, OutputTokenCount, Invocations and InvocationThrottles, for the profile, base-model and account-wide dimensions. | A datapoint for period *p* can be used only after its **measured** first-arrival time (`fetched_at`, from the E1 collector), never earlier. Revised values replace old ones only from their own fetch time. |
| **O3 instrumented oracle** | O2, plus the orchestrator's log of the background client: its schedule, max_tokens, initial reservation estimates and completion events. | Upper-information reference only. It is **not** AWS-internal reservation state, and it is never offered as a deployable design. |

**Leakage rules** (enforced by a replay harness to be built in Stage D):
- A controller gets a feature vector stamped with decision time *t* and
  built only from records available before *t*.
- Treatment labels (B0–B5) and future schedule values are never features,
  in any setting.
- O3 sees background events as they happen: a reservation at its start
  time, a completion at its end time.

## Controllers (E4)

The per-request admission layer stays identical for all of them
(`gateway/app/admission/slo_aware.py`). Only the global budget Ĉ is chosen.

| ID | Controller | Information |
|---|---|---|
| C0 | Static-SLO, fixed Ĉ | none |
| C1 | Original rule-based multiplicative increase/decrease (α 0.15, β 0.7, 15 s) | O1 |
| C2 | Tuned rule-based: α, β and window tuned on **development** seeds only, then frozen | O1 |
| C3 | CloudWatch headroom heuristic: Ĉ = (TPM quota − latest available aggregate usage) × (1 − margin), with the margin tuned on development seeds | O2 |
| C4 | Reservation-aware estimator: estimates hidden pressure from own 429 timing, TTFT inflation and aggregate − own usage | O1 / O2 |
| C5 | Existing safe contextual bandit (`gateway/app/capacity`), plus reservation features where the setting allows them | O1 / O2 / O3 |
| C6 | Predictive controller: forecasts near-future safe headroom from history | O1 / O2 / O3 |
| S | **Shield-only**: hold Ĉ, with SafetyShield contractions only. Separates the effect of learning from the effect of safety overrides. | O1 |

The SafetyShield stays outside every learner, unchanged.

Prediction baselines that C6 (and C5) must beat before any claim is made:
last value, moving average / EWMA, the C3 quota heuristic, and C1.

## Research questions and analysis

- **RQ1 (value of observability):** for each controller family, compare
  O1 vs O2 vs O3 using paired differences over the same workload seeds.
- **RQ2 (value of learning):** within one information setting, compare C5
  and C6 against the best of C0–C4 and S.
- **RQ3 (residual uncertainty):** under O2, does foreground throttling
  still depend on the background group (B1 vs B2, same actual consumption)?
  If yes, CloudWatch aggregates do not fully capture short-term headroom.

## Seeds

| Use | Seeds |
|---|---|
| Training (learners only) | 101–120 |
| Development (C2/C3 tuning, learner hyperparameters) | 201–210 |
| Held-out evaluation | 1–5 (reported) |

Nothing is tuned after held-out results are seen.

## Workload patterns for E5 (background reservation side only)

W1 stationary, W2 periodic, W3 bursty, W4 gradual drift, W5 persistent
stochastic regimes, W6 independent shocks, and W7 mixed with foreground
demand changes.

Demand-side changes (the original seven workload families, unchanged) are
kept separate from reservation-side changes, so their effects are not
confounded.

## Plots (Stage D)

5. Background reservation pressure vs foreground TTFT.
6. CloudWatch usage vs foreground provider throttling, with the reporting
   delay marked.
7. Controller performance across O1 / O2 / O3.

Plots 1–4 belong to E1 and are implemented in `slc/reservation/analysis.py`.
