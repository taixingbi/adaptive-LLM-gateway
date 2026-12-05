# Overnight research report — 2026-12-05

All times are New York time (EST, UTC−5).

| Window | Authorized | Ran | Outcome |
|---|---|---|---|
| 1 | 23:23 (Dec 4) – 07:23 | 23:23 – 23:25 | Stopped: `quotashift-x1-operator` could not invoke Bedrock. 1 request, 0 tokens. |
| 2 | 07:32 – 15:32 | 07:32 – 13:10 | Completed S1, S2, S3, S3b, the E1-L ladder and E1-L formal (70/70 trials). Budget totals carry over from window 1. |

## 1. Executive summary

- **Region root cause.** us-east-2 was hard-coded in the study code (commit `72a865c`, 2026-12-04). Nothing in the AWS environment selected it (§2).
- **Environment.** Everything ran as `ResearchAdmin`, using temporary STS credentials through the `research-admin` profile, in the personal management account 751605536513. The source region was us-east-1. The applied quotas were verified before any traffic (§3).
- **Main result (pre-declared E1-L test, real Bedrock).** Large `max_tokens` reservations did **not** throttle the probes at any delay:
  - Conditioners with `max_tokens` = 10,000 reserved a median **1.97×** the 8M TPM quota at once (minimum 1.08×).
  - **0 of 3,400** probes were throttled in 34 valid large-reservation trials, against 0 in the controls.
  - Every delay cell is *absent*. The pre-declared verdict label is "H0 supported". Read it as **no reservation-induced throttling up to about 2× TPM**; a burst allowance above 2× is not excluded (§5).
  - The reservation ladder found no onset at 1.2× or 2× TPM.
- **Exploratory finding (not pre-declared).** Large `max_tokens` brought on server-side **HTTP 503 "Service capacity limit has been reached"** errors:
  - 336 conditioners in large-reservation (M_hi) trials, against **0** in control trials.
  - In matched pairs, M_hi had more 503s in 14 and the control never did (25 ties); exact sign test p = 1.2 × 10⁻⁴.
  - The effect is small: on average 0.57 percentage points of conditioners (95% CI 0.16–0.98) (§6).
- **CloudWatch.** Per-minute data appeared a median **10 s** after each minute ended (p90 18 s), and no value was ever revised. `EstimatedTPMQuotaUsage` matched the tokens actually consumed (median ratio 1.00) and never reflected the 15.8M reserved tokens (§7).
- **Cost.** Bedrock **$3.46**, **60.6M** tokens and **260,281** requests (warm-ups included), plus CloudWatch reads costing $0.05. All of it is within the $20 / 75M / 400k limits (§9).
- **E2 not run.** It needs the gateway as the foreground workload, and no gateway is deployed in this account (§10).

## 2. Root cause of the previous region selection

| Checked | Finding |
|---|---|
| `AWS_REGION`, `AWS_DEFAULT_REGION` | Not set in the shell. |
| `~/.aws/config` | Every profile has `region = us-east-1`; the SSO session region is also us-east-1. |
| Experiment YAML | `experiments/configs/reservation_e1.yaml` had `target.region: us-east-2`. `experiments/configs/aws.yaml` had `bedrock_region: us-east-2`. |
| Hard-coded values | `slc/aws.py::check_target` rejected any region other than us-east-2. `slc/sim_runner.py` had `TARGET_REGION = "us-east-2"`. |
| SDK initialization | Every client takes its region from those configs (`make_bedrock_client(cfg[...region])`); none relies on the SDK default. |
| Git history | All of these values were introduced in `72a865c` ("Add safe capacity learning study and E1 reservation harness", 2026-12-04). That commit also documents us-east-2 in `gateway/app/config.py` ("The learning-controller study targets us-east-2"). The terraform envs (dev, qa, prod) use us-east-1. |
| E0 manifests | `e0_readiness.json` and `e0_readiness_attempt1_account_verification.json` both record `region: us-east-2`, which came from `reservation_e1.yaml`. |

**Root cause:** a value hard-coded in the study's own configuration and guard code, first committed in `72a865c`. The repository does not record why us-east-2 was chosen.

**Fix (2026-12-05):**
- `reservation_e1.yaml` and `overnight.yaml` already used us-east-1 (E0.2). `aws.yaml`, `slc/aws.py`, `slc/sim_runner.py`, the `gateway/app/config.py` comment and the tests now use us-east-1, with comments.
- Historical run data and manifests are unchanged. `docs/research_iam_policy.json` (least-privilege, superseded) still lists us-east-2 ARNs and is kept as a historical record.

## 3. Verified environment (window 2, before any traffic)

| Item | Verified value | How |
|---|---|---|
| Identity | `arn:aws:sts::751605536513:assumed-role/ResearchAdmin/research-admin` | `sts get-caller-identity` |
| Account | 751605536513: management account of its own organization (FeatureSet ALL); no SCPs attached | `organizations describe-organization`, `list-policies-for-target` |
| Credentials | Temporary STS credentials (12 h). Source user `research-user` may only assume `ResearchAdmin`. Root and corporate SSO were not used. | `research-user` denied `s3:ListBuckets` |
| Permissions | `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream`, `cloudwatch:GetMetricData`, `servicequotas:GetServiceQuota`: allowed | `iam simulate-principal-policy` |
| Source region | us-east-1 (profile, `overnight.yaml` `source_region`) | `aws configure get region` |
| Inference profile | `us.amazon.nova-micro-v1:0` ACTIVE; destinations: us-east-1, us-west-2, us-east-2 foundation models | `bedrock get-inference-profile` |
| Base model | `amazon.nova-micro-v1:0` ACTIVE; ON_DEMAND and INFERENCE_PROFILE | `bedrock get-foundation-model` |

The **source region** (us-east-1) is where requests are sent and where the quota is applied. The **destination regions** (us-east-1, us-east-2, us-west-2) are chosen internally by Bedrock cross-region inference for each request. The client never chooses or observes them.

## 4. Verified quotas (applied, us-east-1, `research-admin`, 07:34)

| Quota | Code | Applied | AWS default (reference only) |
|---|---|---:|---:|
| Cross-region tokens per minute (Nova Micro) | L-DC7FF66C | **8,000,000** | 8,000,000 |
| Cross-region requests per minute (Nova Micro) | L-3F110E0F | **4,000** | 4,000 |
| Model tokens per day (doubled for cross-region) | L-D2912E70 | **5,760,000,000** | 5,760,000,000 |
| Cross-model tokens per day | L-E3F10727 | **150,000,000** | 700,000,000 |

Three readings were identical (22:32 and 23:23 on Dec 4, then 07:34). Designs use the applied values; for cross-model tokens per day, the applied value is lower than the default.

## 5. Real Bedrock results

### 5.1 Calibration and dispatch

| Stage | Result |
|---|---|
| S1 smoke (32 sequential requests, 4 treatments) | 32/32 succeeded; 384 input and ~100 output tokens; time to first token p50 341–363 ms; valid |
| S2 long input (5 × ~15k tokens) | End-to-end 1.16–1.35 s; `max_tokens` 10,000 accepted, 10,001 rejected with ValidationException before inference (0 tokens) |
| S3 threaded dispatcher | Spread 0.04 / 0.27 / 0.86 / 5.30 s at 50 / 200 / 500 / 1,000 requests. Only 50 requests met the pre-declared rule (spread ≤ 0.25 × duration), so E1-L was `blocked-design`. |
| S3b multi-process dispatcher (deviation, §11) | Spread 0.09 / 0.21 / 5.07 s at 1,000 / 1,700 / 2,500 requests; duration 1.16 / 2.07 / 2.74 s. Capacity 1,700. The 2,500-request burst had 11 RPM throttles: about 5,000 requests including warm-ups in roughly a minute, over the 4,000 RPM quota. |

Figure: `experiments/plots/reservation/aws/w2_dispatch_capability.png`.

### 5.2 E1-L reservation ladder (2 reps, "during" probe)

| Rung | Conditioners × (384 + 10,000) | Probe throttle M_hi / M_lo | Conditioner throttle | Status |
|---|---|---|---|---|
| 1.2× TPM | 913 | 0 / 0 | 0 | absent |
| 2.0× TPM | 1,521 | 0 / 0 | 1 RPM throttle among 3,042 | absent |
| 3.0× TPM | 2,282 | — | — | not reachable (dispatch capacity 1,700) |

Onset: none. Under the pre-declared rule the formal experiment then ran at the highest reachable rung, 2×.

### 5.3 E1-L formal (2× TPM; 7 delays × 2 arms × 5 reps = 70 trials)

Design: 1,521 conditioners (`max_tokens` 10,000 in M_hi, 128 in M_lo) and 100 probes (`max_tokens` 128). Seed 20261205; randomized order; 150 s cooldown; aligned to the minute.

| Delay | Valid pairs | Mean M_hi − M_lo probe throttle | 95% CI | Status |
|---|---:|---:|---|---|
| during | 4 | 0.000 | [0, 0] | absent |
| +0 s | 5 | 0.000 | [0, 0] | absent |
| +1 s | 5 | 0.000 | [0, 0] | absent |
| +5 s | 5 | 0.000 | [0, 0] | absent |
| +15 s | 5 | 0.000 | [0, 0] | absent |
| +30 s | 5 | 0.000 | [0, 0] | absent |
| +60 s | 5 | 0.000 | [0, 0] | absent |

- **Validity:** 69 of 70 trials are valid. One was excluded by the pre-declared spread rule: `formal-r1-during-M_hi`, spread 5.24 s, before the warm-up stagger fix (§11). That leaves the "during" cell with 4 pairs.
- **Zero-width CIs:** every paired difference was exactly 0, so the t-intervals have zero width. A per-probe bound is more useful: 0 throttles in 3,400 M_hi probes gives a one-sided 95% upper bound of **0.09%** by the rule of three (ignoring clustering by trial). At the trial level, 0 of 34 M_hi trials had any throttled probe (upper bound 8.8%).
- **Regime check (pre-declared):**
  - Planned conditioner reservation: 16.0M = 2.0× TPM. ✓
  - Measured reservation that actually reached Bedrock (excluding client-side connection failures): median 1.97×, minimum **1.08×** TPM.
  - Post hoc sensitivity analysis dropping M_hi trials below 1.1× (1 trial): same verdict, all cells absent.
- **Verdict (pre-declared rule):** "H0 supported (no measurable reservation effect at any delay)".

Figures: `w2_formal_effects.png`, `w2_reservation_vs_throttle.png`.

### 5.4 Hypotheses

| Hypothesis | Status | Basis |
|---|---|---|
| H1: reservations held while in flight (AWS wording) | **Not supported at ≤ 2× TPM** | No throttling while 1.08–1.97× TPM was reserved at once |
| H2-bucket: delayed replenishment | Not supported at ≤ 2× | All post-completion cells absent |
| H2-window: held for the whole minute | Not supported at ≤ 2× | Same |
| H0: no measurable reservation effect | **Consistent with the data up to ~2× TPM** | The pre-declared label; it cannot exclude a burst allowance > 2× |
| CloudWatch does not show reservations | **Supported** | §7 |

The data cannot separate two explanations:
- **(a)** the documented reservation mechanism exists, but Bedrock's burst capacity for this quota is at least 2× TPM;
- **(b)** reservations are not charged as `input + max_tokens` at admission.

Both imply the same practical point for a gateway: at up to 2× nominal TPM, `max_tokens` headroom did not cause 429s.

## 6. Exploratory finding: 503 "Service capacity limit" scales with `max_tokens`

Not pre-declared; reported as exploratory.

| Arm | Conditioners | HTTP 503 | Client-side connection failures | Trials with any 503 |
|---|---:|---:|---:|---:|
| M_lo (128) | 58,103 | **0** | 2,597 | 0 / 39 |
| M_hi (10,000) | 58,103 | **336** | 3,214 | 14 / 39 |

- **Paired test:** over 39 ladder and formal pairs, M_hi had more 503s in 14 and M_lo never did (25 ties). Exact two-sided sign test **p = 1.2 × 10⁻⁴**. The mean paired difference is 0.57 percentage points (95% t-CI 0.16–0.98 pp).
- **What differs between arms:** the request count and the consumed tokens are the same in both arms (~100 output tokens). Only `max_tokens` differs.
- **Interpretation (tentative):** the serving fleet, not the quota system, may react to large `max_tokens`, for example by reserving capacity for long outputs.
- **Probes unaffected:** probes were not affected by these 503s.
- **What would confirm it:** a pre-declared replication.

Figure: `w2_exploratory_503.png`.

**Client-side noise.** `EndpointConnectionError` and `SSLError` happened in both arms (2,597 vs 3,214), carry no HTTP status, and came from the laptop or network. Time to first token was distorted in the same episodes, so it is not reported as an effect.

## 7. CloudWatch observability

| Measurement | Value |
|---|---|
| Reporting delay, `Invocations` per minute (first poll that returned the minute, minus the minute's end) | Median **10.0 s**, p90 18.2 s, n = 180 minutes. Resolution 20 s (poll interval). The 60 s maximum is a minute that had ended before the monitor started. |
| Revisions after first appearance | **0** of 180 minutes |
| `EstimatedTPMQuotaUsage` ÷ client-measured consumption (input + output), active minutes | Median **1.00** (n = 98). Extremes come from minute-boundary misalignment. |
| Reserved tokens at once in M_hi minutes | ~15.8M, against a CloudWatch estimate of ~0.8M for the same minutes |

CloudWatch reports consumption (input + output). It does not report what `max_tokens` reserved, consistent with AWS's statement that the metric "does not reflect the reservation-based token consumption". A gateway that relies on CloudWatch alone cannot see reservation headroom.

Figure: `w2_cloudwatch_gap.png` (exploratory).

## 8. Plots and data

All plots are from real Bedrock data, in `experiments/plots/reservation/aws/`:
- `w2_dispatch_capability.png`
- `w2_reservation_vs_throttle.png`
- `w2_formal_effects.png`
- `w2_exploratory_503.png`
- `w2_cloudwatch_gap.png`

Summary data: `experiments/summaries/reservation/aws/window2_summary.json`. Regenerate with `python -m slc.reservation.report_window2`.

Raw data (git-ignored; keep a copy): `experiments/runs/reservation/aws/overnight/`. It contains:
- `requests.jsonl` and `warmup.jsonl` for each stage;
- `trials.jsonl` for the ladder and formal stages;
- `CW_delay/observations*.jsonl`;
- `ledger.json` and `manifest.jsonl`.

## 9. Cost and consumption (windows 1 + 2, from the ledger)

| Item | Used | Limit |
|---|---:|---:|
| Requests (including ~129k zero-token warm-ups) | 260,281 | 400,000 |
| Tokens (input 47.9M + output 12.7M) | 60.6M | 75M per day |
| Bedrock cost | $3.46 | $20 |
| **Total cost** | **$3.51** | $20 |
| CloudWatch `GetMetricData` (5,290 metrics) | $0.05 | (counted in the $20) |
| Runtime, window 2 | 5 h 38 min (07:32–13:10) | 8 h |
| Infrastructure | IAM: `ResearchAdmin` role and `research-user` only. Nothing else created. | — |

## 10. Remaining blockers and gaps

1. **3× rung and above.** The laptop dispatcher tops out at about 1,700 requests in flight at once. Testing whether a burst allowance exists between 2× and N× needs higher concurrency: several client hosts, or longer requests with fewer conditioners.
2. **E2 (hidden reservation pressure through the gateway).** Not run. No gateway is deployed in 751605536513, and the paper's account (646821141010) is not reachable from this machine. Given §5, E2 at ≤ 2× TPM would also be expected to show no 429 effect. The 503 signal (§6) is the more promising thing to carry into E2.
3. **Client network noise.** About 5% of conditioners failed to connect, client-side, in some trials. It did not affect the pre-declared outcome but it adds noise to latency.
4. **Root access keys** are still present in the `default` profile. Delete them and enable MFA on root.

## 11. Deviations from the pre-declared plan

All are logged in `docs/RESERVATION_RESEARCH_PLAN.md` → Deviations, and all were made before the data they affect.

| When | Change |
|---|---|
| 07:50 | Burst dispatcher → `mpdispatch`: 8 processes, connections opened in advance with zero-token requests rejected by validation. Designs, rules and seeds unchanged. |
| 08:55 (after 8 of 70 formal trials) | Warm-ups staggered over 15 s. Connection errors 383 → 0; one earlier trial stays excluded. |
| Analysis | Reservation that reached Bedrock computed from raw events, because the executor's `conditioner_reserved_admitted` also counts requests that never connected. Used for the figure and a post hoc sensitivity check only. |

## 12. Recommended next experiments

1. **Replicate the 503 effect with a pre-declared design.** Run M_hi vs M_lo at 1× and 2× TPM, and add a mid arm (`max_tokens` 2,000) to test dose-response. The primary outcome is the paired 503 share. About 10M tokens.
2. **Find the burst allowance.** Run the ladder at 3–5× TPM from two or more client hosts, or use 20k-token inputs with `max_tokens` 10,000 to raise the reservation per request (about 30k each, so 3× ≈ 800 requests). Watch whether consumption confounds H0 (input tokens are billed).
3. **Sustained reservation.** Instead of single bursts, hold 1.5–2× TPM of reservations continuously for 3–5 minutes. That separates a one-off burst allowance from a sustained limit.
4. **E2 in a deployed gateway**, once deployment is approved. Measure 503 and latency for gateway traffic next to an M_hi-style background, rather than 429s.
5. **Learning controller (E3/E4).** Still deferred, but the evidence changed: at ≤ 2× TPM, quota throttling does not depend on `max_tokens`, while service capacity (503) does a little. A controller should track 503s and `max_tokens` exposure, not just TPM.

---

## Addendum (2026-12-05, about 16:30 EST): P0 audit of the exploratory 503 result

The text above is unchanged. The audit (`P0_EVIDENCE_AUDIT.md`) adds four points:

- **The 503s are provider-side.** Bedrock's own `InvocationServerErrors` metric counts 336 for the window and matches the client-observed 503s exactly in every minute.
- **The denominator choice matters a little.** The "0.57 pp, 14 vs 0 pairs" figure uses 39 pairs: 35 formal plus 4 ladder, including the excluded `formal-r1-during` pair. Formal trials only, with the excluded pair removed, give 0.48 pp, 11 vs 0 pairs, p = 9.8e-4. The pooled paired-cluster bootstrap 95% CI is [0.16, 0.88] pp.
- **Request IDs were not recorded for errors.** This is fixed in `client.py` for the next campaign.
- **The 503s are episodic and cluster by connection pool.** Within a trial they bunch up in particular worker processes, each of which has its own client and connection pool.

The result remains exploratory. The confirmatory test is E1-R (`E1R_PREREGISTRATION.md`).
