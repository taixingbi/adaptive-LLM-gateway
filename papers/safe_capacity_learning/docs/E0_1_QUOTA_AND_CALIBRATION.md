# E0.1 — quota verification and reservation calibration (2026-12-05)

**Outcome:** stopped before any billable call. us-east-2 applied quotas are
not verified. The smoke test and the long-input calibration are fully
prepared and guarded.

## 1. Applied quotas (read-only)

| Reading | Region | Identity | TPM (L-DC7FF66C) | RPM (L-3F110E0F) | Nova Micro tokens/day (L-D2912E70) | Cross-model tokens/day (L-E3F10727) |
|---|---|---|---:|---:|---:|---:|
| ~03:15 UTC (E0 attempt 1) | us-east-2 | root | 8,000,000 | 400 | 207,360,000 | 150,000,000 |
| ~03:20 UTC (E0 attempt 2) | us-east-2 | root | 0 | 0 | 0 | 150,000,000 |
| 03:30–03:40 UTC (E0.1) | us-east-2 | root | **0** | **0** | **0** | 150,000,000 |
| 03:30–03:40 UTC (E0.1) | us-east-1 | read-only role and root | 8,000,000 | 4,000 | 5,760,000,000 | 150,000,000 |
| AWS defaults (reference only, never substituted) | both | — | 8,000,000 | 4,000 | 5,760,000,000 | 700,000,000 |

**Discrepancy investigation:**

- The us-east-2 responses carry **no `ErrorReason`**. So 0 is an explicit
  applied value, not a failed lookup.
- The values went from 8M / 400 / 207M to 0 / 0 / 0 between about 03:15 and
  03:20 UTC. E0's successful calls (03:18–03:19) fall inside that window.
  The values have stayed 0 since.
- Most likely explanation: account onboarding or verification. The first
  converse call returned "Your account is currently being verified". After
  verification, us-east-1 shows default-level applied quotas, while
  us-east-2 shows 0.
- **Not established:** whether inference in us-east-2 still succeeds now.
  Testing it would be a billable call, which is not allowed while quotas
  are unverified. Inference succeeding while TPM reads 0 would itself mean
  the displayed applied value is not what is enforced.
- **Verification rule** (`slc/reservation/quota_check.py`): two error-free,
  non-zero, identical readings at least 30 minutes apart. Defaults are
  recorded but never used.
  - **us-east-2: not verified** (0 values).
  - **us-east-1: not yet verified.** It looks consistent, but needs a
    second reading ≥ 30 min later.

## 2. Which AWS account

| Account | Status from this machine |
|---|---|
| 646821141010 (original paper and gateway) | **No credentials or profile on this machine.** Cannot be used or checked. Preferred if you can provide least-privilege access to it. |
| 751605536513 | E0 ran here. The `default` profile is the **root user**. The `quotashift-x1-*` profiles in this account belong to another project; they deny us-east-2 quota reads and were used only for read-only us-east-1 checks. |
| `mini-mipp` profile | SSO organization profile, token expired, not the paper account. Treated as **corporate: not used**. |

**Recommendation:**
1. Don't use root keys. Create a dedicated research IAM user or role in the
   chosen account, with `docs/research_iam_policy.json` attached:
   - invoke only the Nova Micro inference profile and its three destination
     models;
   - read-only quota, CloudWatch and pricing calls;
   - an explicit deny outside us-east-1, us-east-2 and us-west-2.
2. Enable MFA on root and remove root access keys.

## 3. Prepared, not executed: E1 smoke (32 requests)

`python -m slc.reservation smoke --campaign e01-smoke --execute`

- 8 sequential requests per treatment (max_tokens 128, 512, 1024, 4096), on
  the same 8 prompts. Concurrency 1, so no load.
- About 16k input and 3k output tokens, **≈ $0.001**.
- **Output checks:**
  - mean output tokens per treatment within 10 of E1-A;
  - truncation (`stop_reason = max_tokens`) ≤ 1%;
  - stop-reason distribution recorded.
- **CloudWatch reporting delay:** `calibration.poll_cloudwatch_delay`
  polls `GetMetricData` every 30 s for up to 15 min. Delay = first
  appearance − end of period; resolution is the polling interval.

## 4. Prepared, not executed: long-input calibration (5 + 1 requests)

`python -m slc.reservation calibrate --campaign e01-cal --execute`

| # | Input (target) | max_tokens | Purpose |
|---|---|---|---|
| L1 | ~20,000 | 128 | duration and TTFT at 20k input; token accounting |
| L2 | ~20,000 | 1,024 | |
| L3 | ~20,000 | 4,096 | |
| L4, L5 | ~20,000 | 10,000 | the M_hi value E1-L needs; is it accepted? |
| V1 | ~500 | 10,001 | expected `ValidationException`: confirms the 10K maximum |

**Cost:** about 97k input and 0.5k output tokens, **≈ $0.0035**.

**Measured per request:**
- TTFT, total duration and stop reason;
- `inputTokens` from usage, which calibrates the prompt builder (planning
  estimate 18.9k–19.7k);
- **token accounting:** CloudWatch InputTokenCount and OutputTokenCount, and
  EstimatedTPMQuotaUsage, against the per-request usage sums.

Requests are sequential. A throttle stops the calibration with no retry, and
a daily-quota error stops everything.

## 5. Revised E1-L: paired-burst probe with timing sweep

- **Probe delays:** during the burst, and 0, 1, 5, 15, 30 and 60 s after
  the last conditioner completes.
- **One delay per trial:** each is a separate matched trial, so probes
  never interfere.
- **Arms:** M_lo = 128 vs M_hi = 10,000, with matched input and output.
- **Size:** 7 delays × 2 arms × 5 repetitions = 70 trials.

Simulated difference in probe throttle fraction (M_hi − M_lo):

| Scenario (quotas unverified) | Design | during / 0 / 1 / 5 / 15 / 30 / 60 s | Pairs separable (gap ≥ 0.19) | 70 trials |
|---|---|---|---|---|
| 400 RPM, 8M TPM, duration 2 s, dispatch 0.5 s | I = 21k, 260 + 40 | H1: 1,0,0,0,0,0,0 · H2-bucket: 1,.54,.39,0,0,0,0 · H2-window: 1,1,1,1,1,1,0 · H0: all 0 | **all six** | 443M tokens, $15.73, 7 days |
| same, dispatch 3 s | same | H1: **all 0** | H0 vs H1 **not separable** | same |
| 400 RPM, duration 5 s, dispatch 3 s | I = 19k, 280 + 40 | H1 = H2-bucket: .65,0,0,… | H1 vs H2-bucket **not separable** | 428M, $15.21, 6 days |
| 4,000 RPM (us-east-1 reading), duration 2 s, dispatch 0.5 s | I = 1k, 1,400 + 1,040 | H1: .81,0,… · H2-bucket: .88,.55,.44,0,… | all six | 188M, $8.37, 3 days |
| 4,000 RPM, duration 5 s, dispatch 3 s | I = 1.5k, 800 + 1,640 | H2-bucket: .92,.59,.54,.34,0,… | all six | 273M, $11.36, 4 days |

The daily budget is 50% of the 150M cross-model cap (75M/day).

**What the sweep adds:**
- 0–5 s separates H1 from H2-bucket.
- 15–60 s separates H2-bucket from H2-window, and maps the persistence τ.

**Final burst sizes are re-solved after calibration**, from the verified
quotas, the measured duration p50 and p95, and the measured dispatch
spread. The objective is the best minimum pairwise separation, then fewest
tokens.

**Shared assumption:** a token bucket of capacity Q (one minute of TPM)
that refills continuously. A larger burst allowance shrinks every effect. A
null result is reported against that assumption, not as proof of H0.

## 6. Confounders and controls

| Confounder | Control or detection | Status |
|---|---|---|
| RPM throttling | Bursts ≤ 0.8 × verified RPM per minute. Both arms send identical request counts at identical times, so RPM effects cancel in the paired difference. "too many requests" messages are classified `rpm`. | design |
| TPM throttling | This is the signal. "too many tokens" → `tpm`. The M_lo arm must stay below quota (control). | design |
| Provider-side concurrency limits (undocumented) | Same concurrency in both arms, so they cancel in the paired difference. Conditioner self-throttling in the M_lo arm > 5% invalidates the trial. `ServiceUnavailableException` is classified separately. | design |
| Unknown throttle causes | Any message not matching an exact phrase → `unknown`. If > 10% of throttles in a trial are unknown, the trial is labelled cause-unknown and not attributed. | implemented |
| Daily quota | First "too many tokens per day" stops everything. Never retried. | implemented |
| Prompt-length effects | Within a trial both arms use the same input length. E1 (500) and E1-L (≈ 20k) are never compared with each other. TTFT is compared only at matched input. | design |
| Quota-window carry-over | 150 s idle before each trial. Bursts aligned 1 s after a minute boundary. Arm order randomised per (delay, rep). Arm × order interaction reported. | design |
| Actual output-length differences | Same bounded prompt. Mean output tokens per arm must match within 10. Truncation ≤ 1%. Stop reasons reported. | design + E1 checks |
| Client dispatch spread | Measured per trial. Trial invalid if spread > 25% of the measured request duration (otherwise H1 is hidden; see §5). | design |
| SDK retries | Disabled. `retry_count` recorded and must be 0. | implemented |
| External traffic in the account | Account-wide CloudWatch minus own counts. | implemented (collector) |

## 7. Blockers before any billable call

1. us-east-2 applied quotas read 0. **Decision needed:**
   - (a) wait and re-check (`python -m slc.reservation quota-check --region us-east-2`), then open a support case if they stay 0; or
   - (b) approve moving the study's source region to **us-east-1**. It uses
     the same `us.amazon.nova-micro-v1:0` profile, and applied quotas read
     8M / 4,000 / 5.76B there. A second reading ≥ 30 min apart is still
     required.
2. No access to the paper account 646821141010 from this machine.
3. Root credentials. Create the least-privilege research identity first.
4. Cross-model daily cap is 150M (default 700M), which makes E1-L take 3–7
   days. A quota increase request could shorten this.
5. Request duration and dispatch spread are unmeasured. They decide H0 vs H1
   and H1 vs H2-bucket separability.
