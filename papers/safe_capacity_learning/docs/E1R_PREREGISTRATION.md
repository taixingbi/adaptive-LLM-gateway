# E1-R pre-registration: confirmatory replication of max_tokens-dependent capacity 503s

Registered 2026-12-05 (EST), before any E1-R request. Frozen files:

- `experiments/configs/capacity_e1r.yaml`
- `slc/capacity/analysis.py` (`e1r_analyze`, `classify`, `e1r_validity`)
- `slc/capacity/stats.py`
- the trial schedule, sha256 `6cfeb63dc0cd3f94d923d90f043f9c1854c1c45b946fc838a041d3c5b92a8a2e` (`python -m slc.capacity.designs e1r`; `tests/test_capacity.py` pins the hash)

The git commit that adds this file is the registration record. Any later change to these files before the analysis is a deviation and goes in §10.

E1-R does not use any window-2 data as evidence. Window-2 data was used only to plan the sample size (§7).

## 1. Hypotheses

- **H1 (primary):** with the offered workload matched, sending requests with max_tokens = 10,000 (R3) instead of max_tokens = 128 (R1) increases the share of requests rejected by Bedrock with a provider capacity-limit HTTP 503.
- **H0:** no difference in that share between R3 and R1.
- **Secondary, dose-response:** the share is ordered R1 ≤ R2 ≤ R3, with R2 = max_tokens 4,096.

Nothing about Bedrock's internal scheduling, memory or KV-cache allocation is hypothesized or inferred.

## 2. Setting (held constant in every arm)

| Item | Value |
|---|---|
| Account / source region | personal research account 751605536513 / us-east-1 |
| Model | inference profile `us.amazon.nova-micro-v1:0`; Bedrock picks destination regions (us-east-1/us-east-2/us-west-2), which the client cannot observe |
| Prompt | `prompts.prompt_set(1)[0]` (384 input tokens measured; ~100 output tokens, ends with `end_turn`) |
| Decoding | temperature 0.0, topP 1.0; ConverseStream; SDK retries disabled (one attempt) |
| Offered schedule per trial | 1,521 treatment requests fired together at hh:mm:01 on an even minute, plus 100 sentinel requests (max_tokens 128) released once every treatment request has started |
| Dispatcher | `slc.reservation.mpdispatch`; 8 worker processes, each with its own client; one zero-token warm-up per request (maxTokens 10,001, rejected before inference), staggered over the 15 s before warm-up time; identical in every arm |
| Spacing | ≥ 90 s between the end of one burst and the next fire |
| Only difference between arms | max_tokens of the 1,521 treatment requests: R1 128, R2 4,096, R3 10,000 |

At R3 the aggregate nominal reservation of one burst is 1,521 × (384 + 10,000) ≈ 15.8M tokens, about 1.97× the 8M TPM quota. Actual consumption is about 0.74M tokens per trial in every arm.

## 3. Design

- **Randomized complete blocks.** Each block runs R1, R2 and R3 once each, in an order drawn with `random.Random("e1r:20261206")`.
- **30 blocks (90 trials)** in 2 sessions: blocks 1–15 in session 1, blocks 16–30 in session 2. The sessions start at least 12 h apart, at different times of day.
- **Up to 3 replacement blocks (31–33)**, run at the end of session 2, one for each of blocks 1–30 invalidated under §5. Their arm orders are drawn as part of the same frozen schedule.
- **Statistical unit:** the trial, paired within block. Requests within a burst are never treated as independent.

## 4. Endpoints

`analysis.classify` defines each category.

**Primary endpoint:** for each trial, the number of treatment requests with `error_code == ServiceUnavailableException`, HTTP status 503 and "capacity limit" in the message, divided by the number of treatment requests offered (1,521). Requests lost to client transport errors stay in the denominator (intention to treat).

**Secondary endpoints (per trial, by arm):**
- every provider 503
- HTTP 429 share
- unknown provider errors: any other error with an HTTP status
- client transport errors: no HTTP response
- success share
- TTFT p50/p95/p99 and end-to-end p50/p95/p99 of successful requests
- mean and p99 of actual input and output tokens, and the share stopped by `max_tokens`
- nominal reservation offered, and the share of it that reached Bedrock and was admitted
- 503s among the max_tokens 128 sentinels
- 503 counts by worker process
- the CloudWatch per-minute series (Invocations, InvocationServerErrors, InvocationThrottles, token counts, EstimatedTPMQuotaUsage), read after the session

## 5. Validity (outcome-blind; computed before any 503 count is examined)

A trial is invalid if any of the following holds. `analysis.e1r_validity` checks them, and it never reads 503 fields.

- treatment dispatch spread (last start − first start) is more than 0.5 s
- more than 5% of treatment requests got client transport errors
- any warm-up was still running at fire time
- the trial was aborted

If any trial in a block is invalid, the whole block is dropped and the next replacement block runs. The analysis uses the first 30 valid complete blocks in block order. Invalid trials are reported by arm.

## 6. Analysis

**Primary test:** paired difference d_b = y_R3 − y_R1 per valid block. Two-sided paired randomization (sign-flip) test of mean(d) = 0, α = 0.05: exact for ≤ 20 blocks, otherwise Monte Carlo with 100,000 resamples and seed 11.

**Decision rule** (`e1r_analyze`):
- **replicated:** p < 0.05 and mean(d) > 0
- **reversed:** p < 0.05 and mean(d) < 0
- **not replicated:** otherwise
- **practically null:** also reported when the upper 95% t-limit of mean(d) is below 0.1 percentage points

**Reported alongside the decision:**
- the absolute risk difference: mean of the paired differences with a t 95% CI, and the pooled difference with a paired-cluster bootstrap 95% CI (10,000 resamples)
- the relative risk with a bootstrap CI when R1 has any events; otherwise "not estimable"
- the exact sign test, with ties dropped
- the number of blocks
- the between-trial SD per arm
- the number of trials with any 503, per arm

**Secondary analyses** (no multiplicity correction; labeled secondary):
- R2 − R1 and R3 − R2, with the same tests
- Page's L trend test for R1 < R2 < R3: within-block permutation, one-sided, 20,000 permutations
- the primary comparison repeated with the reached denominator, with any provider 503, and with 429s
- 503s by worker process within trials (Monte Carlo test as in the P0 audit)
- session as a descriptive factor

**Note for reading the result.** If R1 has no 503s, as in window 2, a block contributes to the test only when R3 had a 503. Reaching p < 0.05 then needs at least 6 such blocks and none in the opposite direction, since 2/2⁶ = 0.031.

## 7. Sample size

Planning model: a trial has a 503 episode with probability π. When it does, its share is drawn from the 11 positive window-2 shares (0.13–4.7%). R1 episodes have probability 0. Power of the primary test (simulated: 1,000 studies × 1,000 sign flips):

| Blocks | π = 0.32 (window-2 rate) | π = 0.16 (halved) | π = 0.32 and R1 episodes 5% |
|---|---|---|---|
| 16 | 0.42 | 0.04 | 0.25 |
| 24 | 0.84 | 0.21 | 0.51 |
| **30** | **0.96** | **0.36** | **0.59** |
| 40 | 0.995 | 0.65 | 0.69 |

- **Why 30 blocks:** 30 detects the window-2 effect with high probability for about 71M tokens (§8).
- **If the episode rate halves:** a real but halved effect would probably be missed. A "not replicated" result will therefore be reported with its CI and this power table, not as evidence of absence, unless the practical-null rule in §6 also holds.
- **No interim analyses** of the primary endpoint.

## 8. Budget (from `python -m slc.capacity.budget`)

| | Requests (incl. zero-token warm-ups) | Tokens | Cost | Runtime |
|---|---|---|---|---|
| E1-R, 30 blocks | 291,780 | 70.8M | $4.02 | ~3.8 h (2 sessions) |
| E1-R, all 3 replacement blocks | 320,958 | 77.8M | $4.43 | ~4.1 h |

Peak: 3,242 requests per minute, 81% of the 4,000 RPM quota.

## 9. Safety and stopping (`runner.safety_action`, `runner.hard_stop`)

- **Stop at once** on a daily-token-quota message, AccessDenied, an unrecognized client or expired credentials. Never retry.
- **429s:** stop if more than 5% of a trial's requests got 429s.
- **High 503 rate:** if more than 10% of a trial's treatment requests got capacity 503s, pause 10 minutes. A second such trial in a row stops the campaign. This prevents deliberately prolonged overload.
- **Budget:** the gate is checked before every trial against the approved caps, the per-UTC-day cap and cross-model daily quota headroom.
- **Truncated campaign:** if a safety stop ends the campaign early, the analysis runs on the complete valid blocks, labeled "truncated", with the power for that number of blocks.

## 10. Deviations

Every deviation is logged here with time (EST), reason and whether it came before or after any E1-R outcome was seen.

| Time (EST) | Deviation | Seen outcomes? |
|---|---|---|
| — | none yet | — |

## 11. What each outcome means

| Outcome | Statement allowed |
|---|---|
| Replicated | Under matched offered bursts at ~2× nominal TPM, max_tokens 10,000 requests received provider capacity 503s more often than max_tokens 128 requests (effect and CI). No claim about the cause inside Bedrock. |
| Not replicated | The window-2 association was not reproduced at this power. Report the CI, and keep the window-2 finding labeled exploratory. |
| Practically null | Any effect is below 0.1 pp averaged over bursts under these conditions. |
| R2 between R1 and R3 (trend test) | Consistent with dose-response in max_tokens. E1-D separates max_tokens from aggregate reservation. |

---

## Addendum, 2026-12-05 18:53 EST (23:53 UTC): E1-R discontinued

Session 1 ran blocks 1–7 (21 trials) from 22:00 to 22:42 UTC on 2026-12-05, then was paused.

**Why it was paused.** Blocks 3, 5, 6 and 7 were invalid under §5: more than 5% of their treatment requests got client `EndpointConnectionError`, up to 1,386 of 1,521 in one trial. That is more invalid blocks than the 3 replacement blocks. The failures were on the client side (the Mac, the home router or NAT, connection management, or the network path). The exact cause was not established.

**Owner decision.** After the pause, the owner decided not to resume E1-R. The 1,521-request burst design is reclassified as *extreme stress characterization*. The confirmatory analysis in §6 will not be run. No hypothesis is tested on these data.

**Data seen.** Treatment capacity-503 counts per R3 trial were 31, 1, 0, 0, 0, 0, 0 (of 1,521). R1 and R2 had none.

**What replaces it.** The research continues with a new protocol and pre-registration (`REVISED_EXPERIMENT_PROTOCOL.md`, `REVISED_PREREGISTRATION.md`). These data are not pooled with it.

Raw data: `experiments/runs/capacity/capacity-phase-1/` (read-only), manifest `experiments/evidence/capacity_phase1_manifest.json`.
