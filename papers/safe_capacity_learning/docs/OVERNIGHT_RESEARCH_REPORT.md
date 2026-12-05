# Overnight research report — 2026-12-05

**Authorization window:** 04:23–12:23 UTC.
**Stopped at:** 04:25 UTC, on a hard credential blocker. Offline work was
completed afterwards.

## 1. Executive summary

- **No E1, E1-L or E2 measurement was made.** The only authorized
  least-privilege identity for invoking Bedrock is `quotashift-x1-operator`
  (account 751605536513), and it is **not allowed to call Bedrock**. Its
  first smoke request returned
  `AccessDeniedException: … not authorized to perform bedrock:InvokeModelWithResponseStream on …/inference-profile/us.amazon.nova-micro-v1:0 because no identity-based policy allows the bedrock:Invo…`.
- Root, the `quotashift-x1-owner` user (not least-privilege) and the
  corporate SSO profile were deliberately **not** used. No IAM changes were
  made.
- **Completed:**
  - E0.2 region migration to **us-east-1**, with applied quotas **verified**
    (8M TPM, 4,000 RPM; two identical readings 50 minutes apart).
  - Pricing verified.
  - The full overnight pipeline built and tested: ledger, manifest, smoke,
    calibration, dispatch-capability test, E1-L ladder pilot, formal sweep
    and verdicts. It runs unattended once the operator role can invoke
    Bedrock.
  - Simulation studies showing what E1-L can and cannot resolve.
- **AWS cost tonight:** $0.00. **Tokens:** 0. **Requests:** 1 (denied).

## 2. Most important findings

| Category | Finding |
|---|---|
| **Confirmed (AWS, read-only)** | us-east-1 applied quotas for Nova Micro cross-region inference: **8,000,000 TPM, 4,000 RPM, 5.76B tokens/day; cross-model 150M tokens/day.** Two identical, error-free readings: about 03:35 and 04:23 UTC. |
| **Confirmed (AWS, read-only)** | us-east-2 applied quotas still read **0 / 0 / 0**, with no `ErrorReason`, since about 03:20 UTC (they read 8M / 400 / 207M at about 03:15). |
| **Confirmed (AWS)** | us-east-1 on-demand price: Nova Micro input $0.035 / 1M, output $0.14 / 1M (Price List API). |
| **Confirmed (AWS)** | `quotashift-x1-operator` lacks `bedrock:InvokeModelWithResponseStream`. Neither non-root role can read CloudWatch (`ListMetrics` / `GetMetricData` denied). The read-only role can read Service Quotas in us-east-1 but not us-east-2. |
| **Preliminary (E0, 2026-12-04, n = 3 tiny calls, us-east-2)** | `EstimatedTPMQuotaUsage` equalled input + output (10 = 7 + 3 per call), not input + maxTokens. That fits AWS's statement that the metric excludes reservations, and burndown = 1. Streaming TTFT was 452–507 ms. Traffic is reported under `ModelId=us.amazon.nova-micro-v1:0`. |
| **Simulation (not AWS)** | E1-L cannot separate H0 from H1 if Bedrock allows bursts ≥ **1.25× TPM**: separation falls from 0.34 to 0 at a 1.2× design. The pilot was therefore redesigned as a reservation ladder (1.2× / 2× / 3× TPM). |
| **Simulation** | H0 vs H1 needs request duration ≫ burst dispatch spread (gap 0.78 at 2–4 s durations with spread ≤ 0.5 s). H1 vs H2-bucket needs **short** requests (gap 0.5–0.8 at ≤ 1 s, 0 at 4 s). The two questions may need two request-length regimes. |
| **Simulation** | Power of the pre-declared verdict rules: with 5 repetitions per (delay, arm), every hypothesis is recovered (P = 1.00). With 3, H1 drops to 0.75. With 2, none reliably (0.25–0.52, except H0 = 1.0). A 2-rep pilot can screen the operating regime but not decide between hypotheses. |

## 3. Real AWS measurements

| Measurement | Value | Source |
|---|---|---|
| Applied quotas, us-east-1 | 8M TPM, 4,000 RPM, 5.76B tokens/day, cross-model 150M/day | `experiments/runs/reservation/quota_readings.jsonl` |
| Applied quotas, us-east-2 | 0 / 0 / 0 (150M cross-model) | same |
| Pricing, us-east-1 | $0.035 / $0.14 per 1M (input / output) | Price List API, USE1-NovaMicro-* |
| Operator role invoke | denied (1 request, HTTP 403, 0 tokens) | `experiments/runs/reservation/aws/overnight/S1_smoke/requests.jsonl` |
| E0 (us-east-2, yesterday) | 4 calls: converse 447 ms; stream TTFT 452 and 507 ms | `e0_readiness*.json`, `e0_cloudwatch.jsonl` |

No throughput, throttling or reservation measurements exist yet.

## 4–5. Hypotheses

| Hypothesis | Status | Why |
|---|---|---|
| H0: reservation has no measurable effect | **untested** | no E1-L data |
| H1: held while in flight, replenished at completion (AWS wording) | **untested** | no E1-L data |
| H2-bucket: delayed replenishment (alternative, not documented) | **untested** | — |
| H2-window: reservations count for the whole minute (alternative, not documented) | **untested** | — |
| CloudWatch does not see reservations | **preliminary support**, n = 3 | E0 calls only. Not testable tonight: CloudWatch reads denied for non-root roles. |

Nothing is rejected or supported on real data.

## 6. Statistical confidence intervals

None for real data. The design's pre-declared rules are in
`slc/reservation/e1l.py`:
- t-based 95% CI on paired (M_hi − M_lo) probe-throttle differences;
- minimum detectable difference (MDE) 0.19;
- a cell is *present* if the lower CI bound is > 0 and the mean is ≥ MDE;
  *absent* if the upper CI bound is < MDE; otherwise *inconclusive*.

Simulated power is in §2 and `sim_e1l_power.png`.

## 7. Reservation release behaviour

**Not measured.** The probe timing sweep (during, 0, 1, 5, 15, 30, 60 s
after completion, each in a separate matched trial) is implemented and
tested end to end. It ran against a thread-safe, real-time **synthetic**
quota model (`FakeQuotaClient`), where the executor reproduces the H0, H1
and H2-bucket signatures (`tests/test_e1l_executor.py`).

## 8. CloudWatch observability limitations

| Limitation | Source |
|---|---|
| `EstimatedTPMQuotaUsage` "does not reflect the reservation-based token consumption that drives throttling decisions" | AWS docs |
| Period 60 s; reporting delay undocumented; measured only as an upper bound (≤ 391 s) | E0 |
| Cross-region traffic appears under the profile ID, not the base model ID | E0 |
| No authorized non-root identity can read CloudWatch, so the delay measurement and the information-gap study (priorities 3–4) are blocked | tonight |

## 9. Plots and tables

**SIMULATION** (titled as such):
- `experiments/plots/reservation/simulation/sim_e1l_signatures.png`:
  predicted sweep signatures at 1× and 2× burst capacity.
- `experiments/plots/reservation/simulation/sim_e1l_timing_grid.png`:
  separability vs request duration and dispatch spread.
- `experiments/plots/reservation/simulation/sim_e1l_power.png`: verdict
  power vs repetitions.
- Data: `experiments/summaries/reservation/simulation/e1l_simulation_studies.json`.

**SYNTHETIC** dry run (yesterday):
`experiments/plots/reservation/synthetic/dry-run/{none,window,inflight}/e1_plot{1..4}_*.png`.

There are no AWS plots.

**Simulated power** (P of the correct verdict; between-trial SD 0.10):

| Reps | H0 | H1 | H2-bucket | H2-window |
|---:|---:|---:|---:|---:|
| 2 | 1.00 | 0.28 | 0.25 | 0.52 |
| 3 | 1.00 | 0.75 | 0.98 | 1.00 |
| 5 | 1.00 | 1.00 | 1.00 | 1.00 |

**Simulated burst-capacity robustness** (900-conditioner design, which
reserves 1.18× TPM): minimum pairwise separation is 0.34 at 1.0×
capacity, and 0.00 at 1.25×, 1.5×, 2× and 3×.

## 10–11. Cost and tokens

| Item | Amount |
|---|---|
| Bedrock tonight | 1 request (denied), 0 tokens, $0.00 |
| Bedrock yesterday (E0) | 4 calls, about 40 tokens, < $0.0001 |
| CloudWatch | 1 GetMetricData sweep yesterday (about 48 metrics): < $0.001. None tonight (access denied). |
| Infrastructure | none created or modified |
| Budget remaining | $20.00 / 75M tokens / 399,999 requests (ledger: `experiments/runs/reservation/aws/overnight/ledger.json`) |

## 12. Tests

**268 passing:** gateway 106, loadgen 8, study 154. 33 are new tonight:
- `tests/test_e1l_executor.py`: the threaded executor against a real-time
  synthetic quota model, verdict rules, the ladder, resume, and budget
  stop;
- plus updated E0.1 tests.

## 13. Remaining blockers

1. **Bedrock invoke permission** for a non-root research identity. You
   would need to grant `quotashift-x1-operator`, or a new dedicated role,
   at least:
   - `bedrock:InvokeModelWithResponseStream` and `bedrock:InvokeModel` on
     `arn:aws:bedrock:us-east-1:751605536513:inference-profile/us.amazon.nova-micro-v1:0`
     and the three destination foundation-model ARNs;
   - `cloudwatch:GetMetricData` and `cloudwatch:ListMetrics` for the
     CloudWatch work.

   See `docs/research_iam_policy.json`. Not applied, by design.
2. us-east-2 applied quotas are 0 (unexplained; support case if needed).
   The study runs in us-east-1.
3. The paper's gateway account (646821141010) is not reachable from this
   machine, and the gateway may not be deployed in this account. E2 (the
   gateway as foreground) therefore needs either deployment approval in
   751605536513 or access to 646821141010.
4. Unknown before E1-L can be finalised:
   - laptop burst-dispatch capability (S3 measures it);
   - request duration at the chosen input length (S2 and S3);
   - Bedrock's burst allowance (the ladder measures it).

## 14. Recommended next steps

Once invoke permission exists, one command runs everything, guarded by the
ledger and resuming from checkpoints:

```
cd papers/safe_capacity_learning && ../../.venv/bin/python -m slc.reservation overnight --execute
```

| Stage | What it does | Approximate size |
|---|---|---|
| S1 smoke | 32 requests | about $0.001 |
| S2 calibration | 5 × ~20k-token input + 1 rejected `max_tokens=10001` request | about $0.004 |
| S3 dispatch | bursts of 50 / 200 / 500 / 1,000 at max_tokens 128, far below TPM | about 1.1M tokens, $0.05 |
| Re-solve | design from the measured duration and dispatch spread | — |
| E1-L reservation ladder | 1.2× / 2× / 3× TPM rungs reachable within dispatch capability, 2 reps | about 10–15M tokens, under $1 |
| E1-L formal | 7 delays × 2 arms × 5 reps at the onset rung | about 60–70M tokens (bounded by the 75M/day cap; continues the next day if needed), about $3–5 |
| Analysis | pre-declared verdicts | — |

If the ladder shows no onset even at the highest reachable rung, the result
is "no reservation-induced throttling up to k × TPM". It is **not** "H0
true". The next diagnostic would be a smaller-burst design with longer
requests (simulation: H0 vs H1 needs duration ≫ spread).

## 15. Implications for the new paper

- The paper's central empirical question still has no data. Nothing
  tonight supports or refutes hidden reservation pressure.
- Two design results from simulation should shape the paper's method
  section regardless of outcome:
  1. A reservation effect is only identifiable if the experiment reserves
     **more than Bedrock's (unknown) burst allowance**. A null at one rung
     is therefore uninformative. The ladder is the right first measurement.
  2. Distinguishing in-flight release (H1) from delayed release
     (H2-bucket) needs a different request-length regime from detecting
     reservation effects at all.
- CloudWatch's own documentation already concedes it does not expose
  reservations. The information-gap claim (O2 vs O3) still needs E2-style
  data and CloudWatch read access.
- The learning-controller comparison (E3/E4) should stay deferred until E1-L
  establishes whether a reservation effect exists at gateway-relevant
  scales.

## Manifest

- `experiments/runs/reservation/aws/overnight/manifest.jsonl`: one entry
  (S1, blocked) with config, git commit, account, region, quotas,
  timestamps, usage, validation and raw path.
- `experiments/runs/reservation/aws/overnight/ledger.json`: totals and
  experiment status.

These run directories are git-ignored, so keep a copy.
