# E1-S: Sustained reservation pressure, protocol

Status: prepared OFFLINE. Not approved and not in the current approval scope. Gate: E1-R analyzed, plus a new approval.
Config: `experiments/configs/capacity_e1s.yaml`. Feasibility: `python -m slc.capacity.designs e1s`. Analysis: `analysis.e1s_run_summary`, `figures.e1s_timeline`.

## 1. Feasibility: sustained 1.5–2× outstanding reservation cannot be reached within the RPM quota

By Little's law, requests in flight L = arrival rate λ × request duration W. Outstanding nominal reservation is L × (input + max_tokens).

**Inputs:**
- The independent RPM limiter caps λ at 50/s (3,000 RPM, 75% of the 4,000 RPM quota).
- Measured durations are about 1 s for an isolated request and 2–5 s inside 1.5k-request bursts.

| λ (/s) | max_tokens | W (s) | Outstanding nominal (× TPM) | Per-minute nominal flow (× TPM) | Per-minute actual consumption (× TPM) |
|---|---|---|---|---|---|
| 20 | 10,000 | 1 / 2 / 5 | 0.03 / 0.05 / 0.13 | 1.56 | 0.07 |
| 40 | 10,000 | 1 / 2 / 5 | 0.05 / 0.10 / 0.26 | 3.12 | 0.15 |
| 50 | 10,000 | 1 / 2 / 5 | 0.07 / 0.13 / 0.33 | 3.89 | 0.18 |
| 50 | 128 | 1 / 2 / 5 | 0.003 / 0.006 / 0.016 | 0.19 | 0.18 |

**Why higher reservation cannot be held:**
- At most 0.33× TPM can be held outstanding for a sustained period with comparable short outputs.
- Raising it would take one of the following:
  - **Longer requests**, i.e. long outputs. Actual consumption would then differ between arms, which breaks the matched design.
  - **Long inputs.** About 15k input tokens at 50/s is about 45M tokens/min, so the TPM quota would throttle consumption.
  - **More than the RPM quota.** Not allowed.
- 1.5–2× outstanding reservation is reachable only as a short burst, which is what E1-R does.

**What E1-S studies instead:** the sustained *flow* of nominal reservations per minute (1.6–3.9× TPM), with low and matched actual consumption. No load is added beyond this without a new justification.

## 2. Design

- **Arms:**
  - S_lo: max_tokens 128
  - S_hi: max_tokens 10,000
  - Both use the same prompt and a deterministic open-loop schedule at 40 requests/s (2,400 RPM), from a warm pool of connections.
- **Durations:** 15, 30, 60 and 120 s, which is 600–4,800 requests per run.
- **Recovery period:** after each run, a sentinel stream at 2 requests/s (max_tokens 128) for 120 s.
- **Structure:** 3 replicates × 4 durations × 2 arms = 24 runs. Arm order is randomized within each (replicate, duration) pair (seed 20261209), with ≥ 60 s cooldown between runs.
- **Rate limit:** the independent RPM limiter (`client.RateLimiter`) caps the arrival rate whatever the concurrency.

**Budget:** 59,760 requests, 29.0M tokens, $1.65, about 1.6 h. Peak 2,400 requests per minute.

## 3. Measures

From `analysis.e1s_run_summary`, per run, in 1 s bins:
- 503 frequency over time
- time from pressure start to the first capacity 503
- clustering: dispersion index across bins
- temporal autocorrelation of 503 counts at lags 1, 2, 5 and 10 bins
- TTFT p50 in 10 s bins
- recovery: the last 503 in the sentinel stream after pressure ends

**Comparisons:** S_hi vs S_lo, paired within (replicate, duration):
- 503 share, sign-flip test
- time to first 503
- whether the 503 share grows with duration (Spearman correlation within S_hi across durations, sign-consistent across replicates)

## 4. Interpretation limits

- A higher 503 rate under sustained S_hi flow means requests with large max_tokens are rejected more often while that flow continues.
- It does not show that an outstanding-reservation pool is filling up: the design cannot hold outstanding reservation high, so it cannot distinguish the two.
- Temporal structure (autocorrelation, clustering) is described as observed, and feeds E3 as a predictability question only.
