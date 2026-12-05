# Experiment plan — safe learning-based capacity control

Extension of *Adaptive SLO-Aware Admission Control for Multi-Tenant Managed LLM
Gateways* (IEEE BigData 2026). Plan declared 2026-12-04, before any
learning-controller result on real Bedrock existed.

## 1. Question and hypothesis

**Question.** Can a safe online-learning controller find and track a good
forwarding budget Ĉ faster than the existing rule-based multiplicative
increase/decrease controller? It must keep SLO protection, a low provider 429
rate, and tenant isolation, while Bedrock headroom stays opaque and changes
over time.

**H1 (learning helps).** A safe contextual bandit that chooses Ĉ multipliers
from gateway-observable signals reaches each new regime's demand sooner than
the rule-based controller. It does so without lower effective SLO goodput,
a worse P1 P99 TTFT, a higher provider 429 rate, or any safety violation.

**H0 (it doesn't).** The rule-based controller is as good or better on that
tradeoff. We report H0 as a result if that is what the data show.

## 2. Controllers

Every arm uses the same per-request admission logic: tenant TPM and
concurrency limits, TTFT slack, priority and the four pressure bands in
`gateway/app/admission/slo_aware.py`. Only the global budget Ĉ differs.

| Arm | Gateway policy | Ĉ | Notes |
|---|---|---|---|
| `static_c0` | `slo-aware` | fixed 100,000 TPM | |
| `static_cmax` | `slo-aware` | fixed 2,000,000 TPM | |
| `rule_based_adaptive` | `adaptive-slo` | healthy window: Ĉ ← min(Cmax, 1.15 Ĉ); provider 429 or 5xx: Ĉ ← max(Cmin, 0.7 Ĉ) | Original paper controller. Both steps are multiplicative, so it is **not** AIMD. |
| `safe_contextual_bandit` | `bandit-slo` | LinUCB over {×0.60, ×0.80, ×0.90, hold, ×1.05, ×1.15, ×1.30}, behind an external safety shield | **Primary learning arm.** Cold start: a fresh model in every repetition. |
| `safe_contextual_bandit_warm` | `bandit-slo` | Same controller; the model is pre-trained in the simulator on `stochastic_nonstationary` seeds 101–110, then keeps learning online | Secondary arm. Training seeds never overlap evaluation seeds. |

Shared constants (`gateway/app/capacity/defaults.py`, mirrored in
`experiments/configs/controller.yaml`):

- C0 = 100,000, Cmin = 50,000, Cmax = 2,000,000 TPM; control window 15 s.
- Every adaptive run starts at Ĉ = C0. The gateway reset is verified before
  each repetition.

Sequential RL (PPO and similar) is **out of scope** unless §8's escalation
criterion is met.

## 3. Learning controller

- **Decision:** once per 15 s window. One gateway task decides; the others
  are excluded by a Redis `SET NX` claim on that window.
- **Context:** 17 features, all gateway-observable (see
  `gateway/app/capacity/bandit.py::FEATURE_NAMES`):
  - log-position of Ĉ in [C0, Cmax]
  - offered and consumed TPM relative to Ĉ, and the change in demand
  - admission, reject, provider 429 and 5xx rates
  - conditional SLO and effective goodput
  - P50, P95 and P99 TTFT
  - mean queue delay
  - P1 and P3 request fractions

  Nothing internal to the provider is used.
- **Credit assignment:** the reward of window *t* is credited to the action
  taken at the end of window *t−1*. An action the shield overrode is never
  credited.
- **Shield** (outside the learner; `gateway/app/capacity/shield.py`):
  - Forwarded 429 rate > 1% or 5xx rate > 5%: force a contraction of at
    least ×0.7.
  - Any 429 or 5xx below those thresholds: no increase.
  - Invalid or failed policy output: hold, or ×0.7 if there is provider
    pressure.
  - Ĉ is always clamped to [Cmin, Cmax].
  - Every override is logged.

## 4. Reward (pre-declared)

`experiments/configs/reward_weights.yaml` (equal to the gateway defaults; a
test enforces this):

```
reward = 1.0 * effective_slo_goodput
       - 2.0 * provider_429_rate        (per forwarded request)
       - 2.0 * provider_5xx_rate
       - 0.5 * slo_violation_rate
       - 0.2 * min(P99_TTFT / 5000 ms, 2)
       - 0.1 * reject_rate
```

Every component is logged separately for every decision of every arm, the
static and rule-based arms included, so rewards are comparable.
**These weights will not be tuned after test results are seen.** A
change becomes a separate, named experiment (§9).

## 5. Workloads

All workloads use the platform's 100 logical tenants: 10 P1 (TTFT SLO 1 s),
60 P2 (2 s) and 30 P3 (5 s). Per-tenant shares come from `loadgen/traffic.py`
(the busiest 10 tenants carry about 45% of traffic).

| Workload | Shape | Tests |
|---|---|---|
| `load_sweep` | 50→150% of C0 in 120 s steps, long prompts | backend headroom |
| `token_burst` | 500 RPM; 500/64 tokens, then 5000/256 for 120–300 s | token shock without an RPM shock (original Table IV) |
| `noisy_neighbor` | 100% of C0; tenant-007 sends 10× for 180–360 s | isolation; victim metrics over the other 99 tenants |
| `provider_contraction` | 500 RPM; independent Bedrock background load 360–600 s | contraction and recovery |
| `multi_phase_nonstationary` | low → medium → token burst → recovery → RPM burst → recovery → moderate (840 s) | repeated regime tracking |
| `stochastic_nonstationary` | a new regime every U(30, 60) s: rate, token size, tier mix, hot tenants, background pressure | robustness |
| `mixed_shock` (optional) | token burst plus noisy neighbor, then demand plus provider pressure | simultaneous demand- and provider-side change |

The original paper YAMLs under `experiments/` (repo root) are untouched.
`load_sweep` here is a single-run ramp; the original ran each level as a
separate run.

## 6. Seeds and repetitions

- 5 repetitions per (workload, arm); repetition *r* uses workload seed *r* (1–5).
- Policy seed = 10,000 + *r*. It is independent of the workload seed and
  affects only LinUCB tie-breaking.
- For the same workload seed, every arm sees an identical schedule. In the
  simulator, every arm also sees an identical arrival list (tested). Live
  Locust timing is not seeded per request.
- Warm-start training seeds 101–110 are disjoint from evaluation seeds.
- Statistics:
  - Arithmetic mean and sample SD (n−1) over the five per-run values.
  - Per-run tables are always published next to them.
  - Request-level samples are never pooled across runs.

## 7. Metrics

**Primary:**
- effective SLO goodput
- conditional SLO attainment
- P99 TTFT
- P1 P99 TTFT
- admission rate and reject rate
- provider 429 and 5xx rates, both per offered and per forwarded request
- adaptation time (`mean_time_to_cover_demand_s`)
- contraction time (20% and 50%) and recovery time (90%)
- noisy-neighbor victim P99 and victim goodput
- Jain fairness over per-tenant effective goodput
- regret against the best static budget
- safety violations
- shield overrides

Definitions are in `RESULTS_SCHEMA.md`.

## 8. What counts as a win (pre-declared)

`experiments/configs/win_criteria.yaml` compares `safe_contextual_bandit`
with `rule_based_adaptive` per workload, using means over the same seeds.
**All** of the following must hold:

| Criterion | Rule |
|---|---|
| faster adaptation | mean time-to-cover-demand ≤ 0.8 × rule-based |
| goodput not worse | effective SLO goodput ≥ rule-based − 0.02 |
| P1 tail not worse | P1 P99 TTFT ≤ 1.10 × rule-based |
| 429 not worse | forwarded 429 rate ≤ rule-based + 0.002 |
| safe | 0 safety violations |

A higher reward alone is **not** a win. The headline claim needs a WIN on at
least two of `multi_phase_nonstationary`, `stochastic_nonstationary` and
`provider_contraction`, with no NO-WIN caused by a safety, P1-tail or 429
criterion on any workload. The warm-start arm is judged by the same rules
and reported separately. It is never substituted for the primary arm.

**Escalation to sequential RL** is considered only if the bandit fails
*specifically* on delayed-effect workloads, where a myopic one-window reward
cannot see an action's consequences (provider contraction and recovery). It
must also look competitive on the others. The reason is recorded before any
RL work starts.

## 9. Stopping criteria and deviations

- **Stop a campaign immediately** on any "Too many tokens per day" error.
  The environment is recorded as quota-blocked, and the runs are not retried
  that day.
- **Stop a campaign** if any arm records a safety violation on real
  Bedrock. Investigate before continuing.
- **Stop a campaign** if gateway `/health` shows a region or model other than
  us-east-2 / `us.amazon.nova-micro-v1:0`.
- A campaign is complete when 5 repetitions × 4 primary arms × the 6 required
  workloads exist under one campaign ID.
- Baseline parameters (α, β, window, C0, Cmin, Cmax, shield thresholds,
  reward weights) are frozen. Any change becomes a new campaign with its own
  name and an entry below.
- Old runs (the BigData 2026 archive and earlier campaigns) are never mixed
  into a headline table. The aggregator refuses runs whose metadata campaign
  differs.

### Deviations log

| Date | Change | Reason | New campaign |
|---|---|---|---|
| — | — | — | — |

## 10. Order of work

1. Done: implementation, unit tests, simulator dry run (`python -m slc dry-run`).
2. AWS preflight (`aws-preflight --execute`): identity, profile, one smoke
   call, quotas.
3. AWS smoke: `aws_smoke` × `rule_based_adaptive` × seed 1 (about 23k tokens).
4. AWS smoke for `bandit-slo` (checks the controller log and shield path on
   the real gateway).
5. Re-run the baselines (`static_c0`, `static_cmax`, `rule_based_adaptive`)
   on `token_burst` and `provider_contraction` in the current environment.
6. Full matrix, one workload at a time, with the token estimate checked
   before each.
