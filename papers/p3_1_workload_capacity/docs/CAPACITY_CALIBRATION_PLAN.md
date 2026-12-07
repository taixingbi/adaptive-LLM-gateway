# P3.1-A capacity calibration plan

Status: prepared, not run. Code: `p31/sweep.py` (pure logic, tested) and `p31/runner.py` (`a0`, `sweep`).

## 1. Principles

- **Open loop and gradual.** Rates rise gradually. Each step starts with a 10 s linear ramp from 0, then holds steady spacing of 1/rate. No two requests are ever scheduled at the same instant.
- **Bounded.** The sweep never exceeds the quota-safe ceiling, and never goes above a rate that produced a 429.
- **16 RPS is not assumed to be the capacity.** Phase 2 found no boundary up to 16 RPS. P3.1 climbs to the quota-safe ceiling.
- **No invented saturation point.** If no step fails below the ceiling, C_ref is reported as a **lower bound**: "no boundary reached below the quota-safe ceiling".
- **Quota-limited and performance-limited throughput are always told apart** (§5).

## 2. A0: workload calibration (before the sweep)

For each workload:
- 48 requests at 0.5 RPS, so each of the 16 prompts runs 3 times;
- zero-token warm-up first;
- 4 dispatch processes, as in the sweep.

| Check | Rule |
|---|---|
| Input tokens | mean within ±5% of the target (500 or 4,000) |
| Output tokens | median within ±15% of the target (128 or 1,000) |
| Output cap | p99 ≤ 85% of max_tokens, and no stop on `max_tokens` |
| Errors | none |

If a check fails, one adjustment is computed and recorded in `a0_adjustments.jsonl`:
- **Input:** padding sentences are set from the measured tokens per sentence, after about 40 tokens of instruction.
- **Output:** requested points are scaled by target / measured median.

A0 then runs again. A second failure blocks and goes to the owner. Frozen values are written to `workloads_frozen.json`; the sweep refuses a workload that isn't frozen. Actual output lengths are measured, never inferred from max_tokens.

Candidates were sized from P3.0's measured 1,010 tokens for 25 padding sentences:
- 12 sentences give about 502 tokens;
- 101 sentences give about 3,980 tokens;
- 8 points give about 130 output tokens; 60 points give about 1,000.

## 3. Quota-safe ceiling

ceiling(W) = min( 0.8 × RPM / 60, 0.8 × TPM / 60 / (input + max_tokens) )

This uses the conservative "window" reservation model. AWS charges input + max_tokens against TPM when a request starts and returns the unused part when it completes. The ceiling assumes nothing is returned within the minute, so planned use stays at or below 80% of both quotas.

| Workload | Input + max_tokens | Ceiling | Binding quota |
|---|---|---|---|
| W1 | 500 + 256 | 53.3 RPS | RPM |
| W2 | 4,000 + 256 | 25.1 RPS | TPM |
| W3 | 500 + 1,500 | 53.3 RPS | RPM and TPM |
| W4 | 4,000 + 1,500 | 19.4 RPS | TPM |

The ceiling is recomputed with A0's measured input tokens.

## 4. Ladder and steps

Ladder: 0.5, 1, 2, 4 RPS, then ×1.4 per step, ending exactly at the ceiling.

| Workload | Ladder (RPS) | Steps (ladder + midpoint + confirmations) |
|---|---|---|
| W1, W3 | 0.5, 1, 2, 4, 5.6, 7.84, 10.98, 15.37, 21.52, 30.13, 42.18, 53.33 | 12 + 1 + 2 (up to 4 after a failed confirmation) |
| W2 | 0.5 … 21.52, 25.06 | 10 + 1 + 2 |
| W4 | 0.5 … 15.37, 19.39 | 9 + 1 + 2 |

**Step timing.**
- One step every 3 minutes: 10 s ramp, then steady at 45 s on the ladder (60 s for midpoint and confirmation steps, a full TPM minute).
- Then a drain of up to 120 s, and idle time until the next 3-minute mark.
- Only the steady phase is analysed.

**What each step measures:**
- TTFT, TPOT and e2e (p50, p95; p99 descriptive);
- concurrency: dispatched in-flight count, and Little's-law concurrency;
- 429s by stated cause, 503s and other errors;
- SLO attainment, SLO goodput, and achieved over offered;
- actual input and output tokens;
- client health.

## 5. Step classification (in this order)

| Status | Rule | Meaning |
|---|---|---|
| client_invalid | dispatch-lag p99 > 50 ms, or worker CPU p95 > 0.8 core, or client–provider gap p50 > 25 ms (P3.0: 3.7 ms), or any request skipped by the concurrency cap | The client, not the provider, limited the step: *not* a provider result |
| throttled_quota | any 429 whose message names tokens or requests per minute or per day | Quota-limited |
| throttled_unknown | any 429 with another message (raw message kept) | Provider throttling, cause not stated |
| fail_performance | SLO attainment < 95%, or > 1% of sent requests failed, or < 97% of offered requests sent | Performance-limited (503s count here) |
| pass | otherwise | |

## 6. Decision rule (pre-registered; `plan_next`)

1. Climb the ladder while steps pass.
2. At the first non-passing rate r_f (last passing rate r_p), test the midpoint (r_p + r_f)/2 once. The midpoint is skipped when the failure was client_invalid.
3. The candidate is the midpoint if it passed, otherwise r_p. The candidate must pass **2 more confirmations**. A failed confirmation moves the candidate to the next lower passing rate, which must then pass its own confirmations.
4. If every ladder step passes, the ceiling is confirmed twice and C_ref = ceiling is labelled a **lower bound**.
5. There is a limit of 20 steps per workload; on reaching it, the best passing rate is reported as a lower bound.

C_ref is the highest offered rate that met the SLO-attainment target in all of its confirmations. This is the DistServe goodput definition, with a 95% target instead of 90%.

| Result label | When |
|---|---|
| boundary: performance | first failure was fail_performance (latency, errors or 503) |
| boundary: quota (429) | first failure was a 429 naming a quota |
| boundary: provider throttling (cause not stated) | first failure was a 429 with another message |
| lower bound: quota-safe ceiling | no failure up to the ceiling |
| lower bound: client limit | the client gate failed first |

## 7. Safety and stopping conditions

**Before every step:**
- approval is re-read (scope `sweep`);
- the worst case of the step (every output = max_tokens) must fit every cap and the account's rolling-24 h headroom (150M − 20M);
- other account traffic in the last 15 minutes is measured and recorded.

**Before each workload's sweep:** the account's rolling-24 h usage plus that workload's whole worst case must be ≤ 130M. Otherwise the sweep isn't started: wait for usage to age out.

**Stops:**
- **Phase abort:** > 20% 429 or 503 among requests finished in the last 30 s.
- **Hard stop:** daily quota exhausted, or AccessDenied, UnrecognizedClient or ExpiredToken.
- **Throttling:** a 429 is never pursued upward.

## 8. Days, tokens and time

| Day | Workloads | Tokens, expected / worst | Bedrock cost, expected / worst | Steps (worst) | Duration |
|---|---|---|---|---|---|
| 1 | W1, W2 | 43.5M / 75.6M | $1.85 / $3.72 | 32 | about 1.7 h |
| 2 (≥ 24 h later) | W3, W4 | 54.5M / 107.8M | $4.28 / $9.58 | 31 | about 1.7 h |

The repeat at the boundary is built into steps 2–3 of the decision rule: the midpoint plus two confirmations near the boundary.

## 9. Limits of interpretation

C_ref is measured at one time of day per workload. It is a *reference*, not a constant capacity. That is why the campaign measures the temporal variation at fixed rates, and why load levels are described as "fraction of C_ref", not as GPU or provider utilization. C_ref is not a statement about AWS's capacity for anyone else.
