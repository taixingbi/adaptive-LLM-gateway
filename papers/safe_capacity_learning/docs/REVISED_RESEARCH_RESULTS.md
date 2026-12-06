# Revised research results: realistic gateway workloads (capacity phase 2)

Collected 2026-12-05 23:52 – 2026-12-06 02:37 UTC (18:52–21:37 EST) from an EC2 client in us-east-1, sending to `us.amazon.nova-micro-v1:0`.

| Item | Where |
|---|---|
| Pre-registration | `REVISED_PREREGISTRATION.md`, commit `8ad19e8`, tag `prereg/phase2-20261205` |
| Protocol | `REVISED_EXPERIMENT_PROTOCOL.md` |
| Stage reports | `EC2_MIGRATION_REPORT.md`, `LOAD_CALIBRATION_REPORT.md`, `WORKLOAD_CHARACTERIZATION_REPORT.md` |
| Raw data | `experiments/runs/capacity/capacity-phase-2/` (416 files, read-only; manifest `experiments/evidence/capacity_phase2_manifest.json`) |
| Analysis output | `experiments/summaries/capacity/phase2_analysis.json` |
| Figures | `experiments/plots/capacity/phase2_*.png` |

## 1. Summary

- **Errors.** 76,687 requests at realistic gateway loads (1–16 RPS, open loop) produced **no HTTP 429, no HTTP 503 and no client transport errors**. The 95% upper bound on the provider error rate is 0.004%.
- **Latency and load.** Latency did not rise with load up to 16 RPS. Workload shape made no clear difference.
- **Cross-client interference.** A second, independent client had **no measurable effect** on a foreground client (pre-registered equivalence).
- **max_tokens.** Raising max_tokens from 128 to 10,000 did not create errors. It **lowered** TTFT by 37 ms (pre-registered and significant; the direction was not predicted). Requests with max_tokens 10,000 also show a distinct serving signature: near-identical output lengths at temperature 0, and faster decode. The same signature is present in the earlier window-2 and phase-1 data.
- **Stalls.** The only latency disturbances were rare stalls of about 10 s (0.05% of requests). They occurred regardless of our own load, and once they hit two independent clients at the same moment.
- **Conclusion.** No meaningful admission-control problem appears in this operating range, so learning-based admission control is not justified by these data.

## 2. Measurements by stage

| Stage | Windows | Requests | Achieved rate | In flight, mean | 429 / 503 / transport | Median TTFT range across windows (ms) |
|---|---|---|---|---|---|---|
| Smoke | 1 | 30 | 0.5 RPS | 0.1 | 0 / 0 / 0 | 389 |
| C calibration | 6 | 3,398 | 0.8–15.5 RPS | 0.5–9.9 | 0 / 0 / 0 | 277–330 |
| D workload shapes | 12 | 11,454 | 7.8–8.1 RPS | 5.1–6.9 | 0 / 0 / 0 | 272–299 |
| E reservation sensitivity | 24 | 34,446 | about 16 RPS | about 10 | 0 / 0 / 0 | 231–281 |
| F cross-client (A + B) | 32 | 27,359 | A 4 RPS, B 0–12 RPS | — | 0 / 0 / 0 | A: 263–287 |
| **Total** | **75** | **76,687** | | | **0 / 0 / 0** | |

**Peak load.**
- 16 RPS is 960 RPM, 24% of the RPM quota.
- Actual consumption was at most 0.45M tokens/min, 5.6% of the TPM quota.
- Nominal outstanding reservation was at most about 83k tokens (R3 at 16 RPS), 1% of TPM.

**Client reliability** (EC2, every window):
- 0 transport errors.
- Every scheduled request was dispatched.
- Dispatch lateness p99 ≤ 0.53 ms.
- CPU ≤ 0.2 cores and ≤ 28 open file descriptors.
- ≤ 24 HTTPS connections, opened once and reused.
- Request IDs on 100% of responses.

## 3. Reservation sensitivity (E, confirmatory)

**Design.** 8 blocks × 3 arms × 90 s at 16 RPS (Poisson). Within each block the arrival times and prompts were identical across arms. All 24 windows were valid.

| Endpoint (R3 − R1, paired by block) | Mean | 95% CI | Sign-flip p | Blocks + / − | Holm | Pre-registered reading |
|---|---|---|---|---|---|---|
| Provider error share | 0 | [0, 0] | 1.0 | 0 / 0 | not rejected | **Equivalent** (margin ±0.2 pp) |
| Median TTFT (ms) | **−37.3** | [−42.8, −31.9] | 0.0078 | 0 / 8 | **rejected** (≤ 0.025) | **Difference**: R3 is faster |

**Secondary measures, means of block values** (no multiplicity claims):

| Arm | max_tokens | TTFT p50 / p95 / p99 (ms) | E2E p50 / p95 (ms) | Success RPS | SLO goodput RPS | Mean output tokens | Nominal outstanding | Estimated consumption outstanding | Stopped by max_tokens |
|---|---|---|---|---|---|---|---|---|---|
| R1 | 128 | 272 / 387 / 576 | 616 / 808 | 15.95 | 15.92 | 96.1 | 5.1k | 4.8k | 0.5% |
| R2 | 4,096 | 273 / 396 / 976 | 613 / 816 | 15.95 | 15.88 | 96.2 | 45.7k | 4.9k | 0 |
| R3 | 10,000 | **235 / 315 / 447** | **496 / 608** | 15.95 | 15.94 | 94.6 | 82.9k | 3.8k | 0 |

**Paired differences.**
- R3 − R1: e2e p50 −121 ms [−128, −114]; e2e p95 −199 ms [−243, −155]; TTFT p95 −73 ms [−102, −43]. Each is 8 of 8 blocks, p = 0.0078.
- R2 − R1: no difference on any latency measure (TTFT p50 +0.9 ms [−3.8, 5.6]).
- Throughput and SLO goodput: no differences.
- R1 truncation: 0.5%, below the pre-registered 1% deviation threshold.

**Exploratory observations on the max_tokens 10,000 requests** (`phase2_tokens_serving_signature.png`):

- **Near-identical outputs.** At temperature 0, R1 and R2 return the prompt's most common output length only **20%** of the time; R3 does so **96%** of the time.
- **Faster decode.** Median decode time per token after the first is 3.58 / 3.54 / **2.78** ms (R1 / R2 / R3).
- **Lower provider-reported latency.** Bedrock's own `latencyMs` median is 612 / 609 / **491** ms.
- **Seen before.** The same pattern is in the earlier data, from a different client host and under extreme bursts:

| Dataset | Share at the most common output length, max_tokens 10,000 | Share, max_tokens 128 | Decode per token, 10,000 vs 128 |
|---|---|---|---|
| Window 2 (bursts) | 61% | 14% | — |
| Phase 1 (bursts) | 62% | 15% | 3.9 vs 5.6 ms |

- **Possibly related.** All 336 window-2 HTTP 503s were on max_tokens 10,000 requests.

**Reading.** At realistic load, max_tokens did not affect provider errors in either direction. It affected latency in the opposite direction to the "reservation pressure" hypothesis: 10,000 was faster. A setting between 4,096 and 10,000 changes how Bedrock serves a request in a way the API can observe, through output determinism, decode speed and provider latency.

This study does **not** identify why: a different deployment, engine configuration, routing target or region are all possible. Nominal reservation (input + max_tokens) is a client-side quantity and is not claimed to represent any AWS-internal allocation. The window-2 503s fit the idea that this serving path has its own capacity behaviour under extreme bursts, but that remains a hypothesis.

## 4. Cross-client interference (F, confirmatory)

**Design.** Client A: Poisson at 4 RPS, max_tokens 128, its own process, identical schedule in every condition. Client B: independent, under four conditions. 8 reps × 90 s; all 32 A windows were valid.

| Endpoint (A, B2 − B0) | Mean | 95% CI | p | Holm | Reading |
|---|---|---|---|---|---|
| A median TTFT (ms) | +1.8 | [−6.9, 10.5] | 0.66 | not rejected | **No interference** (inside ±13.7 ms) |
| A provider error share | 0 | [0, 0] | 1.0 | not rejected | **No interference** (inside ±0.2 pp) |

| Condition | B rate (RPS) | B max_tokens | A TTFT p50 (ms) | A TTFT p95 | A E2E p95 | A SLO goodput (RPS) | B's own TTFT p50 | A/B errors |
|---|---|---|---|---|---|---|---|---|
| B0 none | 0 | — | 273 | 417* | 834 | 4.01 | — | 0 / — |
| B1 | 4 | 1,024 | 273 | 372 | 781 | 4.02 | 275 | 0 / 0 |
| B2 | 12 | 10,000 | 275 | 379 | 774 | 4.03 | **239** | 0 / 0 |
| B3 | 0–12 | mixed | 276 | 389 | 802 | 4.03 | 253 | 0 / 0 |

\*One B0 window (rep 2) held a 10 s stall, which explains B0's higher tail. That stall happened with no background traffic at all.

No foreground measurement supports cross-client interference at aggregate demand of up to 16 RPS. Ordinary quota contention was not reached: there were no 429s, and aggregate demand was ≤ 24% of RPM and ≤ 6% of TPM. B's own TTFT reproduces the E effect (max_tokens 10,000 faster) in an independent client process.

## 5. Observability and temporal structure (G, exploratory)

- **CloudWatch reporting delay.** Polled every 15 s during E and F (112 minutes with traffic). A minute's `Invocations`, `InputTokenCount` and `EstimatedTPMQuotaUsage` first appeared a median of **6 s** after the minute ended (max 10 s, an upper bound given the polling interval). They were **never revised** afterwards. This is consistent with window 2 (median 10 s, p90 18 s, at 20 s polling).
- **Nominal vs actual.** At R3, nominal outstanding reservation was 22× estimated consumption: 82.9k against 3.8k tokens. There was no error or latency penalty; R3 was faster.
- **Transient stalls.** 35 of 76,687 requests (0.05%) had TTFT above 2 s, up to 17.9 s. They clustered in 6 windows, each within roughly a 10 s span:

| Window | Requests with TTFT > 2 s |
|---|---|
| E-b01-R2 | 17 |
| F-r2-B0 (A) | 7 |
| F-r3-B1 (B) | 6 |
| F-r3-B1 (A) | 1 |
| E-b02-R1 | 3 |
| E-b02-R2 | 1 |

  In F-r3-B1 the two independent clients stalled at the same moment (t ≈ 68 s). The stalls appeared at every max_tokens setting and with or without background load. Under the pre-registered SLO they caused only a few SLO misses, and no request failed.
- **Predictability.** The stalls did not follow our own load, shape or max_tokens. CloudWatch publishes 1-minute data with about 6 s delay, too coarse for 10 s events. Within this data, nothing a gateway could observe would have predicted them.

## 6. Is there a meaningful, predictable admission-control problem?

**Not in this regime.** Up to 16 RPS the provider showed:
- no errors;
- no load-dependent latency;
- no workload-shape effect;
- no cross-client interference;
- a max_tokens effect that favours large max_tokens.

The only disturbances (about 10 s stalls in 0.05% of requests) are external, rare and not predictable from gateway-side signals.

A gateway in this regime needs only:
- deterministic enforcement of the configured quotas (RPM, TPM, daily tokens);
- ordinary timeouts and retries for stalls.

PPO, sequential RL or bandit tuning are **not scientifically justified** by these measurements, and none was trained.

## 7. Negative, inconclusive and unexpected results

| Result | Type |
|---|---|
| No provider errors at realistic loads (0 / 76,687) | Negative (no capacity pressure) |
| Workload shape (W1–W6) had no clear effect | Negative (descriptive, 2 reps) |
| No cross-client interference (pre-registered equivalence) | Negative |
| max_tokens has no effect on errors (pre-registered equivalence) | Negative |
| max_tokens 10,000 lowers TTFT and e2e (pre-registered difference, direction not predicted) | Unexpected |
| A distinct serving signature for max_tokens 10,000, in three datasets | Unexpected, exploratory; mechanism unknown |
| Where between 4,096 and 10,000 the change happens | Not tested; open |
| Causes of the ~10 s stalls | Not identified; open |

**Limitations.**
- One account, one model and profile, one source region, one evening (UTC 2026-12-05/06).
- Synthetic prompts of two lengths.
- 8 blocks and reps per confirmatory test.
- Loads ≤ 16 RPS and ≤ 6% of TPM.
- Account-wide usage by other workloads was not controlled; the account has other projects.

## 8. Budget and resources

| | Requests | Tokens | Bedrock | CloudWatch | EC2 |
|---|---|---|---|---|---|
| Phase 1 (carried over) | 68,082 | 14.69M | $0.838 | < $0.001 | — |
| Phase 2 | 76,687 | 38.13M | $2.139 | $0.018 | about $0.45 (2.95 h c7g.xlarge + gp3 + IPv4) |
| **Campaign total** | **144,769** | **52.82M** | **$2.98** | **$0.02** | **about $0.45** |
| Ceiling | 360,000 | 95M (60M per UTC day) | $8 (Bedrock + CW) | | $5, 12 h |

**Daily quota.** The rolling 24 h account usage peaked at about 114M of 150M (F preflight 100.4M + F 13.4M). The 30M safety margin was never breached, and no daily-quota or credential stop occurred.

**Teardown** (2026-12-06 02:38–02:40 UTC):
- instance terminated, and its volume deleted on termination;
- security group, key pair, instance profile and role `slc-capacity-ec2-client` deleted;
- local key file and SSH alias removed;
- no `Project=slc-capacity-phase2` resources remain.

All data was copied to the Mac and verified (411 files, identical SHA-256) before termination.

## 9. Recommended next stage

1. **Map the max_tokens boundary** (exploratory, cheap). Sweep max_tokens from 4,096 to 10,000 at about 4 RPS, reading the serving signature (output-length determinism, decode time per token, `latencyMs`). Then check whether the boundary depends on the inference profile (in-region model vs cross-region profile). This is the most informative open question, and it is relevant to gateway design.
2. **Stall characterization** (cheap, passive). Run a long low-rate probe (for example 1–2 RPS for several hours across times of day) to estimate stall frequency, duration and co-occurrence. That tells whether timeouts and retries, or hedged requests, are the right gateway response.
3. **Quota-bound regime, only if the paper's question needs it.** Admission control matters near the configured TPM/RPM/daily limits. Those are known, deterministic limits, best handled by token-bucket enforcement. Any experiment there must be planned around the 150M cross-model daily quota.
4. **Paper framing.** The data do not support "hidden provider capacity pressure" at realistic loads. The window-2 503s remain an extreme-stress, exploratory observation. A contribution about adaptive admission should rest on quota-level control and on the max_tokens serving-path observation, not on learned capacity prediction.
