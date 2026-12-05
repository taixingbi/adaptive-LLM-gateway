# Results schema

## Layout

```
experiments/
  configs/        pre-declared: controller, reward_weights, win_criteria, simulator, aws
  workloads/      *.yaml workload families
  policies/       *.yaml arms
  runs/<mode>/<campaign>/<scenario>/<policy>/seed_<n>/
  runs/<mode>/<campaign>/_static_grid/...   static budgets for regret (simulator)
  runs/<mode>/<campaign>/_warm/<policy>.json   warm-start model + training seeds
  runs/aws/preflight.json
  summaries/<mode>/<campaign>/              aggregate tables + verdict
  plots/<mode>/<campaign>/
```

- `mode` is `sim` (offline simulator) or `aws` (real Bedrock).
- A *campaign* is one comparable batch: the same code, configs and time
  period. Aggregation reads exactly one (mode, campaign) and refuses
  mismatched metadata.

## Per-run files

| File | Content |
|---|---|
| `requests.jsonl` | one line per request decision (schema below) |
| `controller.jsonl` | one line per control decision, for every arm including static |
| `capacity_trace.csv` | `t, capacity, action, source` (t = seconds from run start; first row is the start value) |
| `phase_trace.csv` | per 15 s: `t, phase, offered_rpm, offered_tpm, input_tokens, max_tokens, background_tpm` (+ `headroom_tpm_hidden` in the simulator only) |
| `metadata.json` | provenance (below) |
| `summary.json` | `{metadata, ...metrics}` |
| `raw/` (aws only) | S3 JSONL exactly as the gateway wrote it |
| `locust_scenario.json` (aws only) | the segment schedule Locust ran |

### `requests.jsonl`

These fields match the gateway's `/v1/infer` event:

- **Identity and request:** `tenant_id`, `tier`, `input_tokens`,
  `output_tokens`, `queue_ms`, `ttft_ms`.
- **Admission:** `decision` (`ADMIT` | `REJECT`), `reason`, `slo_met`,
  `platform_tpm_budget` (Ĉ at the decision).
- **Provider outcome:** `bedrock_429`, `bedrock_5xx`, `bedrock_error_code`,
  `daily_quota_exhausted`.
- **Target:** `bedrock_region`, `model_id`.

The simulator adds `phase`, `arrival_ts`, `decision_ts` and `finish_ts`
(seconds from run start), `estimated_tokens` and `provider_util`.

### `controller.jsonl`

| Field | Meaning |
|---|---|
| `controller` | `static_c0`, `rule_based_adaptive`, `safe_contextual_bandit`, … |
| `t` | seconds from run start (aws: from `ts` − Locust start) |
| `capacity_before`, `capacity_after` | Ĉ around the decision (stored as an integer) |
| `action`, `applied_multiplier`, `source` | source ∈ static, rule, bandit, shield, failsafe, idle |
| `proposed_index`, `proposed_multiplier` | the learner's raw proposal (bandit) |
| `shield_override`, `shield_reason`, `clamped` | safety layer outcome |
| `reward` | components + `term_*` + `total` (null for an empty window) |
| `learned_from_previous` | whether this step updated the model |
| `features`, `scores` | bandit context vector and per-action UCB scores |
| `stats` | the window's `WindowStats.to_dict()` (counts, rates, TTFT histogram and percentiles, tier mix, tokens) |

### `metadata.json` (all required; a test enforces this)

| Group | Fields |
|---|---|
| Run identity | `run_id`, `mode`, `campaign`, `scenario`, `workload_family`, `policy`, `controller`, `gateway_policy` |
| Seeds | `workload_seed`, `policy_seed`, `sim_seed` |
| Code state | `git_commit`, `git_dirty` |
| Target | `aws_region` (target Bedrock region), `model_id`, `backend` (`simulator` \| `bedrock`) |
| Time | `timestamp_utc` (UTC) |
| Provenance | `workload_fingerprint` (hash of segments, background, victim and provider overrides), `config_sha256` (per config file), `python_version`, `warm_start` |
| Size | `duration_s`, `n_requests`, `n_decisions` |

## Metric definitions (`summary.json`)

All values are per run. Rates divide by offered requests unless they say
`_forwarded`.

| Metric | Definition |
|---|---|
| `effective_slo_goodput` | admitted ∧ SLO met / offered |
| `conditional_slo_attainment` | admitted ∧ SLO met / admitted |
| `admission_rate`, `reject_rate` | ADMIT / offered, REJECT / offered |
| `p50/p95/p99_ttft_ms` | percentile over admitted requests with a TTFT (shared `analysis/metrics.py`) |
| `p1_p99_ttft_ms` | the same, P1 tenants only |
| `provider_429_rate`, `provider_5xx_rate` | provider 429 or 5xx / offered (original paper definition) |
| `provider_429_rate_forwarded`, `provider_5xx_rate_forwarded` | provider 429 or 5xx / admitted (used by the shield and the win criteria) |
| `jain_fairness` | Jain's index over per-tenant effective goodput, all tenants with traffic |
| `non_victim.*`, `victim_p99_ttft_ms`, `victim_effective_slo_goodput`, `jain_fairness_non_victim` | the same metrics over the 99 non-victim tenants (noisy-neighbor and mixed workloads) |
| `mean_time_to_cover_demand_s` | mean over segments of the time from segment start to the first decision with Ĉ ≥ min(segment offered TPM, Cmax). A segment already covered at its start scores 0. One that never reaches the target is censored at its length (`adaptation_censored` counts these). |
| `mean_time_to_low_reject_s` | mean over segments of the time to the first window with reject rate < 5% |
| `contract_20_s`, `contract_50_s` | time from pressure start until Ĉ ≤ 80% / 50% of Ĉ at pressure start |
| `recover_90_s` | time from pressure end until Ĉ ≥ 90% of Ĉ at pressure start (null if never) |
| `safety_violations` | decisions with Ĉ outside [Cmin, Cmax], plus increases applied while the forwarded 429 rate > 1% or 5xx rate > 5% |
| `shield_overrides`, `failsafe_actions` | counts from `controller.jsonl` |
| `reward_<component>_mean` | mean of each logged reward component over decisions |
| `regret_vs_best_static` | (best static goodput at the same seed among budgets with forwarded 429 ≤ 1%) − run goodput. Null when no static budget meets the cap. |
| `regret_vs_best_static_unconstrained` | the same, without the 429 cap |

Regret reference set:
- In the simulator: `_static_grid` (50k–2M).
- On AWS: the `static_c0` and `static_cmax` arms only.

The reference is recorded in `regret_reference`.

## Aggregates (`summaries/<mode>/<campaign>/`)

| File | Content |
|---|---|
| `<scenario>_per_run.csv` | one row per run, headline metrics |
| `<scenario>_summary.csv` | `policy, n_runs, metric, mean, sd, n`. sd is the sample SD (n−1); n counts the runs where the metric is defined. |
| `<scenario>_summary.md` | the readable table |
| `summary.json` | all of the above |
| `verdict.json`, `verdict.md` | each pre-declared win criterion, with candidate and reference values and pass/fail |

## Simulator caveats

The simulator exists to validate code paths, logging and analysis. It is not
evidence about Bedrock:

- Provider headroom (3M TPM), the throttle curve and the TTFT model are
  stylised and uncalibrated.
- Background load is a constant TPM stream, not real requests.
- Queue polling is every 100 ms (the gateway polls every 50 ms).
- Arrivals are Poisson. Live Locust uses jittered pacing.

Simulator tables carry the caption "Not evidence about Bedrock." They never
go in the paper's results section.
