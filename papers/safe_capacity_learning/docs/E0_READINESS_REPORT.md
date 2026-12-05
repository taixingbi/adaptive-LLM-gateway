# E0 readiness report — 2026-12-04

Raw records:
- `experiments/runs/reservation/e0_readiness.json` (final, status ok)
- `e0_readiness_attempt1_account_verification.json` (first attempt)
- `e0_cloudwatch.jsonl`

These are under `experiments/runs/`, which git ignores; keep a copy if they
matter.

## E0 results

| Check | Result |
|---|---|
| AWS identity | Account **751605536513**, `arn:aws:iam::751605536513:root`. This is the **root user**, and **not** the BigData paper's account (646821141010). |
| Inference profile | `us.amazon.nova-micro-v1:0`, "US Nova Micro", SYSTEM_DEFINED, status **ACTIVE**. Routes to us-east-1, us-west-2 and us-east-2. |
| Converse access | Attempt 1: `AccessDeniedException: Your account is currently being verified`. Attempt 2, about a minute later: OK (7 in / 3 out tokens, 447 ms). |
| Streaming access | OK twice: HTTP 200, TTFT 507 ms and 452 ms, stop reason end_turn |
| Daily-quota error | not seen |
| Pricing (us-east-2, on-demand, Price List API) | input $0.035 / 1M, output $0.14 / 1M, cache write $0.00, cache read $0.00875 / 1M. **Verified.** |
| CloudWatch | Before any call: no AWS/Bedrock series at all. After E0: data under `ModelId=us.amazon.nova-micro-v1:0` and account-wide; **none under `amazon.nova-micro-v1:0`**. Metrics present: Invocations, InputTokenCount, OutputTokenCount, EstimatedTPMQuotaUsage, InvocationLatency, TimeToFirstToken. Period 60 s. |
| CloudWatch reporting delay | Only an upper bound so far (≤ 391 s; one fetch, long after the calls). It will be measured by polling during the smoke stage. |
| EstimatedTPMQuotaUsage | Equalled input + output (10 = 7 + 3 per call), not input + maxTokens (23). That fits AWS's statement that it excludes reservations, and burndown = 1. Only n = 3 tiny calls. |

## Applied quotas: NOT stable

| Quota (us-east-2) | Code | 1st reading | 2nd reading (direct get) | AWS default | Adjustable |
|---|---|---:|---:|---:|---|
| CRIS tokens/min, Nova Micro | L-DC7FF66C | 8,000,000 | **0** | 8,000,000 | yes |
| CRIS requests/min, Nova Micro | L-3F110E0F | 400 | **0** | 4,000 | no |
| Tokens/day, Nova Micro ("doubled for cross-region calls") | L-D2912E70 | 207,360,000 | **0** | 5,760,000,000 | no |
| Cross-model max tokens/day | L-E3F10727 | 150,000,000 | 150,000,000 | 700,000,000 | — |

- The Nova Micro values changed within minutes, during account
  verification.
- Calls **succeeded while TPM/RPM/TPD read 0**, so the applied values don't
  currently match observed behaviour.
- Planning below uses the first non-zero reading (8M TPM, 400 RPM), with the
  150M cross-model daily cap as the binding budget.
- `quota_assumptions.verified` stays **false**, so the formal runner will not
  start.

## Three distinct quantities (never interchanged)

| Quantity | What it is | Formula |
|---|---|---|
| Cumulative reserved per minute | a flow: Σ (input + max_tokens) of requests started in a minute | RPM × R |
| Outstanding in-flight reservation | a level: reservation held right now by requests not yet finished | λ × L × R gross; λ × L × (R − C) beyond what final consumption charges |
| Actual final consumption | input + cache writes + output × burndown | RPM × C |

**Hypotheses:**
- **H0:** pressure = consumption.
- **H1:** + λ·L·(R − C), held while requests are in flight.
- **H2:** + λ·(L + τ)·(R − C), held τ seconds beyond completion. An
  alternative, not documented by AWS. Variants are a delayed-refund bucket
  and a fixed-minute window.

**Little's law:** `quota.littles_law_check` compares the sampled
time-average of in-flight requests with λ × L inside a steady-state window,
and the planning latency with observed durations. It can only be validated
on real request durations; E0's three tiny calls are not enough.

## Revised E1 feasibility (500-token input, ~100 output)

#### RPM quota 400 / TPM 8M (planning latency 1.2 s; H2 = 60 s persistence)

| Treatment | Level | RPM | Cumulative reserved/min | Outstanding in flight (gross) | Outstanding beyond consumption | Consumed/min | H0 / H1 / H2 pressure (% of TPM) |
|---|---|---:|---:|---:|---:|---:|---|
| E1-A | 0.25x | 100 | 0.06M (1%) | 1k | 0k | 0.06M | 0.8/0.8/0.8 |
| E1-B | 0.25x | 100 | 0.10M (1%) | 2k | 1k | 0.06M | 0.8/0.8/1.3 |
| E1-C | 0.25x | 100 | 0.15M (2%) | 3k | 2k | 0.06M | 0.8/0.8/1.9 |
| E1-D | 0.25x | 100 | 0.46M (6%) | 9k | 8k | 0.06M | 0.8/0.8/5.8 |
| E1-A | 0.8x | 320 | 0.20M (3%) | 4k | 0k | 0.19M | 2.4/2.4/2.5 |
| E1-B | 0.8x | 320 | 0.32M (4%) | 6k | 3k | 0.19M | 2.4/2.4/4.1 |
| E1-C | 0.8x | 320 | 0.49M (6%) | 10k | 6k | 0.19M | 2.4/2.5/6.2 |
| E1-D | 0.8x | 320 | 1.47M (18%) | 29k | 26k | 0.19M | 2.4/2.7/18.7 |

Plan: 80 runs, 67,200 requests, 40.3M tokens, $2.12, 8 h

#### RPM quota 4,000 / TPM 8M (planning latency 1.2 s; H2 = 60 s persistence)

| Treatment | Level | RPM | Cumulative reserved/min | Outstanding in flight (gross) | Outstanding beyond consumption | Consumed/min | H0 / H1 / H2 pressure (% of TPM) |
|---|---|---:|---:|---:|---:|---:|---|
| E1-A | 0.25x | 1,000 | 0.63M (8%) | 13k | 1k | 0.60M | 7.5/7.5/7.9 |
| E1-B | 0.25x | 1,000 | 1.01M (13%) | 20k | 8k | 0.60M | 7.5/7.6/12.8 |
| E1-C | 0.25x | 1,000 | 1.52M (19%) | 30k | 18k | 0.60M | 7.5/7.7/19.3 |
| E1-D | 0.25x | 1,000 | 4.60M (57%) | 92k | 80k | 0.60M | 7.5/8.5/58.4 |
| E1-A | 0.8x | 3,200 | 2.01M (25%) | 40k | 2k | 1.92M | 24.0/24.0/25.1 |
| E1-B | 0.8x | 3,200 | 3.24M (40%) | 65k | 26k | 1.92M | 24.0/24.3/40.8 |
| E1-C | 0.8x | 3,200 | 4.88M (61%) | 98k | 59k | 1.92M | 24.0/24.7/61.7 |
| E1-D | 0.8x | 3,200 | 14.71M (184%) | 294k | 256k | 1.92M | 24.0/27.2/187.0 |

Plan: 80 runs, 672,000 requests, 403.2M tokens, $21.17, 8 h

**Reading:**
- At 400 RPM, no level is reservation-sensitive. H0 and H1 predict the same
  pressure (≤ 2.7% of TPM). Only the H2 window variant reaches 18.7%, and
  that is still far below quota.
- So E1 is now the **low-pressure control**. It asks whether max_tokens
  alone changes TTFT or latency, plus a quota-free baseline for E1-L.
- At 4,000 RPM, E1-D at 0.8× would test the H2 window variant (187% vs 27%
  under H1). That plan exceeds the 400k-request campaign cap you asked to
  keep, so 4,000 RPM is not planned.

## Revised E1-L feasibility (paired-burst probe, design only)

Each trial:
- A conditioner burst runs with max_tokens 128 or 10,000. Input and actual
  output are matched.
- A 40-request probe follows, either concurrently, 0.5 s after the last
  conditioner completes, or 65 s later.
- The outcome is the probe throttle fraction, M_hi minus M_lo, paired by
  repetition.

Simulated prediction, with designs from `probe.solve_by_simulation`:

| Scenario | Design | Per trial | 30 trials | H0 / H1 / H2-bucket / H2-window (concurrent, after, next) |
|---|---|---|---|---|
| 8M TPM, 400 RPM, request duration 2 s | I = 21,000, 260 conditioners + 40 probes | 6.33M consumed; 8.8M reserved at M_hi | 190M tokens, **$6.74**, **3 days** (≤ 75M tokens/day) | (0,0,0) / (1,0,0) / (1,0.46,0) / (1,1,0) |
| 8M TPM, 400 RPM, request duration 5 s | I = 19,000, 280 + 40 | 6.11M | 183M, $6.52, 3 days | (0,0,0) / (1,0,0) / (1,**0**,0) / (0.97,0.97,0) — H1 and H2-bucket **not separable** |
| 8M TPM, 4,000 RPM (default), 2 s | I = 1,000, 1,400 + 1,040 | 2.68M | 81M, $3.59, 1 day | (0,0,0) / (0.81,0,0) / (0.88,0.5,0) / (1,1,0) |
| applied 0 / 0 / 0 | — | — | — | infeasible |

**Limits of the design:**
- It assumes a token bucket of capacity Q (one minute of TPM) that refills
  continuously.
- If Bedrock grants more burst capacity than that, every effect shrinks. A
  null result would then be reported against that assumption, not as proof
  of H0.
- H1 vs H2-bucket depends on the request duration of ~20k-token inputs. That
  needs a few calibration calls, which are not approved.

## Expected statistical sensitivity (5 paired repetitions, t with df = 4)

| Outcome | Assumed SD of paired difference | Minimum detectable difference (95%) |
|---|---|---|
| E1-L probe throttle fraction (40 probes; binomial SD ≤ 0.08 within a trial) | 0.15 | **0.19** (predicted discriminating effects 0.46–1.0) |
| same, pessimistic | 0.25 | 0.31 |
| E1 P50 TTFT (control) | 25 ms | 31 ms |
| E1 P99 TTFT (control) | 85 ms (run-level P99 SDs of 42–84 ms in the paper's Table IV) | 105 ms |

These are planning assumptions. The real SDs come from the smoke stage and
E1.

## Throttle-cause attribution

`client.classify_throttle` maps only exact observed message phrases:

| Message contains | Cause |
|---|---|
| "too many tokens per day" | daily_quota |
| "too many tokens" | tpm |
| "too many requests" | rpm |
| `ServiceUnavailableException` (error code) | service_unavailable |
| anything else | **unknown** |

The raw message is always stored. AWS does not document a machine-readable
cause.

## Remaining blockers

1. Applied Nova Micro quotas read 0 and disagree with behaviour.
   - Re-check read-only after verification settles:
     `aws service-quotas get-service-quota --service-code bedrock --quota-code L-DC7FF66C --region us-east-2`
     (likewise L-3F110E0F and L-D2912E70).
   - If they stay 0, open a support case to restore the defaults (see the
     bedrock-runtime README).
2. RPM read 400 and **not adjustable** at the first reading (default
   4,000). This is what forces the burst design and 3-day E1-L budgets.
3. The cross-model daily cap is 150M (default 700M). It binds E1-L to about
   11–12 trials per day.
4. Root credentials are in use. An IAM user or role is recommended,
   including by the bedrock-runtime README.
5. This account is not the gateway's account. E2 needs the gateway and the
   background client in the **same** account to share a quota pool: either
   deploy the gateway in 751605536513, or run the study in 646821141010.
6. Request duration for ~20k-token inputs is unknown, and decides H1 vs
   H2-bucket separability.
7. CloudWatch reporting delay is unmeasured: only the ≤ 391 s upper bound so
   far.
