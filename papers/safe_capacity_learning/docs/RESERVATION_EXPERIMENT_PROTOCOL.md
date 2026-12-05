# E0 / E1 protocol — token reservation characterisation

Declared 2026-12-04, before any E1 measurement. The configuration lives in
`experiments/configs/reservation_e1.yaml` (its hash is recorded in every
run's metadata). Quota facts and unknowns are in `AWS_QUOTA_SEMANTICS.md`.

## E0 — readiness (no experiment traffic)

`python -m slc.reservation e0` prints the commands. With `--execute` it runs
each once and writes `experiments/runs/reservation/e0_readiness.json`.

| Step | Check | Fails E0 if |
|---|---|---|
| identity | `sts get-caller-identity` | error |
| inference_profile | `bedrock get-inference-profile` for `us.amazon.nova-micro-v1:0`, us-east-2 | error, or `status` ≠ ACTIVE |
| quotas | Service Quotas: every Nova Micro quota, plus per-day quotas | — (values are recorded) |
| converse_smoke | one `converse` call, maxTokens 16 | error; "Too many tokens per day" → `quota_blocked`, stop |
| stream_smoke | one ConverseStream call via boto3 (the AWS CLI has no event streams) | error or daily quota |
| cloudwatch_metrics | `list-metrics` in AWS/Bedrock; which `ModelId` values exist | — (recorded) |
| pricing | `pricing get-products` for AmazonBedrock in us-east-2 | — (recorded) |

**After E0, before the formal run:**
1. Copy the applied TPM, RPM and tokens-per-day values into
   `quota_assumptions`, and Nova Micro prices into `pricing_assumptions`.
2. Set `verified: true` on both blocks.
3. Record the change in the deviations table below.

The formal runner refuses to start while either block is unverified.

## E1 question

Does max_tokens affect Bedrock throttling or latency when actual token
consumption is held about constant?

## Controlled variables

| Variable | Setting |
|---|---|
| Target | `us.amazon.nova-micro-v1:0` in us-east-2, via ConverseStream (TTFT) |
| Decoding | temperature 0, topP 1, no stop sequences, no prompt caching |
| Prompts | 16 deterministic prompts (`slc/reservation/prompts.py`), about 500 input tokens each. Each asks for 8 numbered sentences of 8–10 words (about 100 output tokens). Prompt *i* is the same text in every treatment. |
| Arrivals | Within a (sweep, level, repetition) block, every treatment gets the identical Poisson schedule and prompt sequence, from seed `arrival_seed:sweep:level:rep`. |
| Treatments | E1-A/B/C/D: max_tokens 128 / 512 / 1024 / 4096 (nominal reservations 628 / 1012 / 1524 / 4596) |
| Order | Treatment order randomised within each block (`block_order_seed`). Blocks run repetition by repetition. |
| Carry-over | 120 s idle cooldown after each 240 s run. The first 30 s of each run is excluded as warm-up. |
| SDK | botocore retries disabled (`total_max_attempts: 1`), so every provider answer is one recorded event. |

The reservation and consumption numbers above are theoretical. Actual input
and output tokens come from the stream's usage metadata.

## Load design

Two independent sweeps:

1. **Open-loop rate sweep**: Poisson arrivals at 0.25, 0.5 and 0.8 × the
   **verified** RPM quota. Dispatch never waits for completions. Each
   request's dispatch lag is recorded.
2. **Closed-loop concurrency sweep**: 8, 32 or 128 workers, each sending its
   next request when the previous one finishes.

Feasibility at 8M TPM (`python -m slc.reservation feasibility --rpm R`):

| Applied RPM quota | Outcome of the declared design |
|---|---|
| 400 (historical) | every level is "not-sensitive": E1 would be **inconclusive by design** |
| 4,000 (README default) | E1-D at 0.5× and 0.8× reserves 115–184% of quota while consuming 15–24% (window-discriminating). This tests the window model only. |

**Known issues with the declared design** (need a decision before the
formal run; not changed silently):

1. At 4,000 RPM, 5 reps × 3 rate levels × 4 treatments plan about 496k
   requests. That exceeds the declared campaign cap of 400k.
2. The closed-loop c128 level implies about 6,400 RPM at 1.2 s latency. That
   is above any plausible RPM quota and the per-run request cap. With a
   400-RPM quota even c8 saturates RPM. Concurrency levels need to be tied
   to the verified quota.
3. With 500-token inputs, the in-flight model cannot be told apart from "no
   reservation effect". The gap is ≤ 3% of quota.
   `experiments/configs/reservation_e1_long_PROPOSED.yaml` (E1-L) addresses
   this: 2,200-token inputs, max_tokens up to 10,000, 0.8× a ≥ 3,000 RPM
   quota, about $1.16 per run. **Proposed only.**

## Per-request record (`requests.jsonl`)

- **Identity and schedule:** `request_id`, `aws_request_id`, `seq`,
  `scheduled_t`, `dispatch_lag_ms`.
- **Timing:** `start_ts`, `first_token_ts`, `end_ts`, `ttft_ms`, `e2e_ms`,
  `provider_latency_ms`.
- **Tokens:** `input_tokens`, `max_tokens`, `output_tokens`, `stop_reason`,
  `cache_read_tokens`, `cache_write_tokens`.
- **Quota maths:** `nominal_reservation`, `estimated_consumption`,
  `reservation_minus_consumption`.
- **Outcome:** `http_status`, `error_code`, `error_message`, `throttled`,
  `daily_quota_exhausted`, `retry_count`, `success`.
- **Labels:** `sweep`, `level`, `treatment`, `rep`, `prompt_index`.

`cloudwatch.jsonl` is collected after each run's cooldown, for the run
window plus 2 minutes. It covers the metrics in AWS_QUOTA_SEMANTICS, under
three dimension variants (profile ID, base model ID, account-wide), at
period 60 s, as Sum (with Average and p99 for latencies). Every observation
carries `fetched_at`. Raw rows are kept; values are never read as
instantaneous balances. Account-wide minus own counts estimates external
traffic in the same account.

## Per-run metrics (`summary.json`)

| Metric | Definition |
|---|---|
| `provider_429_rate` | throttled / requests |
| `successful_request_rate` | successes / requests |
| `other_error_rate` | other errors / requests |
| `p50_ttft_ms`, `p95_ttft_ms`, `p99_ttft_ms` | over successes |
| `p99_e2e_ms` | over successes |
| `actual_tpm` | Σ estimated consumption / minutes |
| `offered_reserved_tpm` | Σ nominal reservation / minutes |
| `offered_rpm` | requests / minutes |
| `reservation_to_consumption_ratio`, `reservation_minus_consumption` | means over the run |
| `mean_output_tokens`, `sd_output_tokens`, `truncation_rate`, `stop_reasons` | output-length checks |
| `dispatch_lag_p99_ms`, `max_retry_count` | client checks |

All are computed over [warm-up, duration).

## Validity checks (per block; any failure makes E1 INVALID)

- truncation (`stop_reason = max_tokens`) ≤ 1% in every treatment;
- |mean output tokens − E1-A| ≤ 10 tokens;
- dispatch lag p99 ≤ 250 ms (the client actually met the open-loop
  schedule);
- no SDK retries observed.

## Statistics and classification (pre-declared)

- **Per (sweep, level, treatment):** mean and sample SD over the 5
  repetitions; per-run values are always published.
- **Paired differences vs E1-A** within each block for the 429 rate, P99
  TTFT and actual TPM: mean, SD, t-based 95% CI (df = n−1) and a bootstrap
  95% CI.
- **Measured regime per run:**
  - *window-discriminating*: offered reserved TPM ≥ 1.0 × quota and
    actual TPM ≤ 0.5 × quota.
  - *bucket-discriminating*: actual ≥ 0.8 × quota and estimated outstanding
    gap ≥ 0.05 × quota.
  - Otherwise *not-sensitive*.

**E1 outcome:**

| Label | Condition |
|---|---|
| INVALID | any validity check failed |
| INCONCLUSIVE | no load level reached a sensitive regime. This is never reported as "no effect". |
| RESERVATION_EFFECT_DETECTED | at a sensitive level, a treatment's 429-rate difference vs E1-A has a t-CI lower bound > 0 |
| NO_EFFECT_DETECTED_AT_SENSITIVE_LEVELS | otherwise |

The result is interpreted against the two models in AWS_QUOTA_SEMANTICS:
- An effect at window-discriminating levels supports the window model.
- No effect there argues against it. It is not evidence about the in-flight
  model, which needs E1-L.

## Guardrails (declared; enforced in `client.Guard` and `runner.check_plan`)

| Limit | Value |
|---|---|
| requests per run / per campaign | 20,000 / 400,000 |
| reserved tokens per run | 300M |
| estimated cost per run / per campaign | $3 / $60 (at the pricing assumptions; refused until verified) |
| run duration | ≤ 600 s |
| planned tokens per day | ≤ 50% of the verified tokens-per-day quota |
| emergency stop | creating `experiments/runs/reservation/STOP` stops dispatch at once |
| daily quota | the first "Too many tokens per day" stops the run and the campaign (`QUOTA_BLOCKED`); never retried |
| throttling | recorded and never retried. A run aborts only if > 90% of requests throttle over 60 s. |
| overwrite | an existing run directory is never overwritten; use a new campaign |

The shield and these guardrails limit exposure. They **do not** guarantee
zero provider 429s or zero SLO violations.

## Stop conditions for the formal E1 campaign

- daily quota error;
- E0 older than 6 h, or not `ok`;
- any validity failure in the smoke stage;
- the cost guard tripping;
- the emergency stop file existing.

## Deviations

| Date | Change | Reason | Campaign |
|---|---|---|---|
| 2026-12-04 | Prompt padding set to 9 sentences (planning estimate ≈ 500 tokens) | Stage A calibration; no measurements yet | — |
| 2026-12-04 | After E0: E1 becomes the low-pressure control; rate levels {0.25, 0.8} × RPM; concurrency levels = ceil(λ × observed L) with an independent arrival-rate limiter; pricing verified; daily budget = 150M cross-model cap | E0 readings (400 RPM, not adjustable); approved by the user (concurrency planning, keep campaign cap, keep a low-load control) | — |
| 2026-12-04 | E1-L redesigned as a paired-burst probe (`reservation_e1_long.yaml`, `slc/reservation/probe.py`) testing H0 / H1 / H2; design approved for offline validation only | Steady-rate designs cannot separate H1 from H0 at 400 RPM | — |
| 2026-12-05 | E0.2: source region migrated to us-east-1 (same CRIS profile). us-east-2 applied quotas read 0. us-east-1 verified 8M TPM / 4,000 RPM by two identical readings 50 min apart. | Overnight authorization; quota rule unchanged | overnight |
| 2026-12-05 | E1-L pilot replaced by a reservation ladder (conditioner reservations 1.2x / 2x / 3x TPM, 'during' probe, 2 reps) before the 7-delay formal sweep. Hypotheses, MDE 0.19 and verdict rules unchanged; declared in `slc/reservation/e1l.py` before any E1-L data. | Simulation: a burst allowance >= 1.25x TPM erases every effect at a single 1.2x rung | overnight |
| 2026-12-05 | E1-L gains a 7-delay probe timing sweep (one delay per matched trial) and validity rules for dispatch spread and conditioner self-throttling; billable stages require two stable non-zero quota readings ≥ 30 min apart | User E0.1 instructions; simulation showed slow dispatch hides H1 | — |
| 2026-12-04 | Throttles classified by exact message phrase (daily_quota / tpm / rpm / service_unavailable) or **unknown** | AWS exposes no machine-readable cause | — |
