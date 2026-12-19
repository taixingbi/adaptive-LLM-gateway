# P3.1 pre-registration: workload-aware temporal capacity variability

Registered 2026-12-07, before any P3.1 data. No P3.1 request has been sent. The P3.0 data, which the author has seen, motivated the questions; it is not reused as P3.1 data.

All hypotheses are two-sided, and no direction is assumed. "Near capacity" means near C_ref(W) as defined in `CAPACITY_CALIBRATION_PLAN.md`. When C_ref is a lower bound, it means near the quota-safe ceiling, and is reported that way.

## 1. Hypotheses

| RQ | H1 | H0 |
|---|---|---|
| RQ1 | The temporal SD τ of session median TTFT differs between heavy and light load | τ_heavy = τ_light |
| RQ2 | τ differs between workloads: W2 vs W3, long vs short input, long vs short output | No workload difference |
| RQ3 | SLO attainment, goodput or the 429 rate of a fixed near-capacity condition differs between sessions by more than sampling explains | All sessions of a condition share one distribution |
| RQ4 | The A/A false-flag rate of common detectors depends on load level | No load dependence (descriptive; see §5) |
| RQ5 | (a) The reference probe's position changes the measured TTFT. (b) A same-session probe reduces τ and false flags without losing power | (a) No order effect. (b) Probe adjustment does not reduce errors |

## 2. Units and data

- **Unit:** the session (condition × block).
  - A session is analysed only if its status is `completed`.
  - Missed, aborted, crashed and blocked sessions are counted and reported, never imputed.
  - All failed requests are kept; failures count as not meeting the SLO.
- **Session statistics:** in the steady measurement phase, the medians of TTFT, TPOT = (e2e − TTFT)/(output − 1), and e2e, over successful requests; then
  - SLO attainment (met / sent);
  - SLO goodput / offered rate;
  - 429 and 503 shares of sent requests.

  The ramp is excluded. The same statistics are computed for the reference probe.
- **Within-session sampling variance:** the request bootstrap of the log median (400 draws).

## 3. SLOs and capacity definitions (fixed now)

| | TTFT | TPOT | e2e |
|---|---|---|---|
| W1 (500 / 128) | 1,000 ms | 10 ms | 3,000 ms |
| W2 (4,000 / 128) | 1,500 ms | 10 ms | 3,500 ms |
| W3 (500 / 1,000) | 1,000 ms | 10 ms | 12,000 ms |
| W4 (4,000 / 1,000) | 1,500 ms | 10 ms | 12,500 ms |

A request meets the SLO if it succeeds and all three limits hold.

A sweep step passes if:
- SLO attainment is ≥ 95%;
- ≤ 1% of sent requests fail;
- ≥ 97% of offered requests are sent;
- the client gates hold.

C_ref and its labels follow `CAPACITY_CALIBRATION_PLAN.md` §6.

## 4. Primary analyses

**Temporal variability.**
- τ_c² = max(0, var_b(y_cb) − mean_b(v_cb)), where y is the session log median and v its sampling variance.
- Reported as a percentage, exp(τ) − 1.
- Uncertainty is a **delete-one-block jackknife over the 6 blocks**, applied jointly to all conditions, with a t(5) interval.

*Design note, made before data.* A with-replacement block bootstrap was tried in synthetic validation and rejected. With 6 blocks it duplicates sessions and shrinks the between-session SD. In one synthetic run the estimate fell at the top edge of its own 95% interval.

**RQ1.**
- Primary endpoint: the pooled Δ = mean over workloads of (τ_heavy − τ_light), in log units.
- Amplification is supported if the 95% CI of the pooled Δ lies above 0, and reversed if it lies below 0.
- Also reported:
  - per-workload Δ and the medium level;
  - τ for TPOT and e2e;
  - the temporal sensitivity β_c, the slope of a condition's deviations on a time-local common factor (other workloads' sessions within ±30 min), with jackknife CIs.

**RQ2.** Three contrasts of τ averaged over load levels, each with a jackknife CI:

| Contrast | Definition |
|---|---|
| Input-heavy vs output-heavy | W2 − W3 |
| Long vs short input | (W2 + W4 − W1 − W3) / 2 |
| Long vs short output | (W3 + W4 − W1 − W2) / 2 |

**RQ3.** For each condition:
- homogeneity tests: pooled resampling of the per-request SLO indicator (2,000 resamples, as in P3.0); also of the per-request TTFT;
- the range across sessions of attainment, goodput/offered and 429 share;
- the number of sessions with any 429;
- the dispersion index of 429 counts.

The four heavy conditions form the primary family, with Holm correction at α = 0.05.

## 5. False regressions (RQ4) and calibration (RQ5)

**Negative controls.** Every pair of sessions of the same condition (15 per condition, 60 per load level) is an A/A comparison, so every flag is false.

| Detector | Rule |
|---|---|
| N1 | Mann–Whitney on per-request TTFT, p < 0.05 |
| N2 | \|change of median\| > 5% |
| N3 | 95% bootstrap CI of the log median ratio excludes 0 |
| C2 | 95% bootstrap CI of the difference-in-differences against the same-session probe excludes 0 |

Rates are reported per load level. Pairs share sessions, so the rates are descriptive.

**Positive controls (synthetic, labelled as such).** Session j's TTFT is multiplied by 1.05, 1.10 or 1.20, and the flag rate is computed for each.

**Detector judgement.** Following the instruction not to trade real detection for fewer false positives, a detector is judged by **total error = false-flag rate + (1 − flag rate at a +10% injection)**. A detector is not called better unless its total error is lower. Both components are always reported. Synthetic validation already shows C2's limited power with a 60-request probe: 18–53% at +10%.

**RQ5(a) order effects.**
- **Probe position:** probe-first minus probe-last mean log median, for the measurement and for the probe, each with a jackknife CI. "Order effect" means the 95% CI excludes 0.
- **Slot position:** the residual (session minus condition mean minus block mean) against slot 1–12, by Spearman ρ with a within-block permutation p.
- **Carryover:** the residual after a heavy session minus after a light or medium session (descriptive).

**RQ5(b) raw against adjusted.**
- For each condition, τ is reported raw and probe-adjusted, where y' = y_measure − y_probe and its variance is the sum of the two.
- **Both are co-primary, and neither is preferred a priori.** P3.0's adjustment reversed a day/night contrast.

## 6. Freeze rule (after calibration, before the campaign)

1. A0 frozen for all four workloads.
2. C_ref(W) established for all four workloads, as a boundary or as a lower bound.
3. Absolute rates = level × C_ref(W), rounded to 0.01 RPS.
4. Measurement duration M: the largest multiple of 5 s, at most 300 s, such that the campaign's worst-case tokens in any rolling 24 h are ≤ 115M. M is common to all 12 conditions (§7).
   - **C1:** if M ≥ 30 s in `one_day` mode (24 h), run as specified.
   - **Otherwise**, the owner's pre-selected fallback, recorded in the config before any data:
     - **C2 `two_day`:** the same 72 sessions, 6 blocks of 4 h starting every 8 h; M re-solved;
     - **C3 `fixed_load`:** 24 h with the reference scaled to the largest s that allows M = 60 s, labelled "fixed load, not capacity";
     - **stop.**
   - If the chosen fallback is also infeasible: stop and ask.
5. The schedule (Williams square, seed 20261207), rates, M and block starts are hashed into `frozen_design.json`. The campaign refuses to run if the hash changes.
6. Rates are never adapted during the campaign.

## 7. Design decisions fixed now

- **M is common to all conditions.** A longer light-load session would average out more short-term fluctuation and bias RQ1 towards finding amplification.
- **The reference probe** is the same workload at 0.5 RPS for 120 s (60 requests), first or last. Positions are balanced: 3 and 3 per condition, 6 and 6 per block.
- **Heavy level:** 90% of C_ref, inside the specified 90–95%, chosen for margin from the boundary.

## 8. Sensitivity analyses

- **Without sessions affected by other traffic:** sessions with any other-model invocations in the account during [S − 60 s, S + 900 s) are excluded, and τ and the RQ1 endpoint are recomputed.
- **Lower-bound workloads:** if any C_ref is a lower bound, RQ1 is reported separately for boundary and lower-bound workloads.

- **Steady part only (A1):** see §10.

## 9. What will not be claimed

- Anything about AWS scheduling, routing, fleet state or other customers' traffic. Client-side and CloudWatch measurements can't identify them.
- Recurring daily or weekly periodicity.
- Capacity in any sense beyond "the highest offered rate meeting this SLO, for this client, in this account, at this time".
- Results for other models, regions or tiers.

## 10. Amendments

| Time (America/New_York) | Change | Data seen |
|---|---|---|
| 2026-12-07 11:58 | Owner approval recorded: scope workload_calibration, sweep, campaign; fallback `two_day`; `fixed_load` not approved; $45 cap. | none |
| 2026-12-07 12:06 | **A1, measurement adequacy (owner request §5).** At freeze, for every condition: (a) steady part M − E2E_p95(W) ≥ 30 s, where E2E_p95(W) is the largest E2E p95 of the sweep's passing steps at rates ≤ C_ref(W); (b) ≥ 30 measured requests. If either fails, the design is infeasible and the campaign stops for review: M is already the largest the budget allows, so it cannot be lengthened. Primary analyses unchanged. Added sensitivity analysis: RQ1 and τ recomputed using only measurement requests scheduled ≥ ramp + E2E_p95(W) after the measurement start (`sensitivity_steady_only`). | none (no P3.1 data exist) |
| 2026-12-08 06:50 | **A2, W2 workload calibration (owner-approved).** One more A0 adjustment is allowed (max_adjustments 1 → 2). The 2nd adjustment sets points by linear interpolation between the last two measured attempts (W2: 8 pts → 90.5, 11 pts → 148 ⇒ 10 pts; padding 102). Same ±15% / ±5% gate; a third failure stops the workload. Applies to all workloads. | W2 A0 attempts 0–1 (output lengths only); W1 sweep (W2 has no capacity data) |
| 2026-12-13 10:58 | **A3, W4 workload calibration (owner-approved).** W4 output lengths are bimodal (≈820–1,000 and ≈1,160–1,310 tokens), so interpolation cannot stabilise the median. (a) The A0 tail rule becomes output p99 ≤ 0.90 × max_tokens (1,350) for all workloads (was 0.85; W1–W3 passed 0.85). (b) W4 is re-run once as a confirmation at its attempt-1 setting (72 points, padding 102); it is frozen only if median within ±15% of 1,000, p99 ≤ 1,350, input within ±5% and no max_tokens stops; otherwise W4 stops. (c) The bimodal output distribution is reported as a limitation; per-request output tokens are analysed alongside E2E. | W4 A0 attempts 0–2 (output lengths only); W1–W3 sweeps (W4 has no capacity data) |
| 2026-12-18 22:51 | **A4, campaign resumption (owner-approved).** On 2026-12-15 23:17 ET the cost-cap guard blocked session 58 (58/72 completed). The reused P3.0 ledger counted EC2 cost as wall-clock time since the first start (≈193 h, $29.7) although the instance was stopped 2026-12-09 to 12-14; actual running time ≈41 h (≈$6.8; CloudTrail and Cost Explorer), so the ledger showed $44.9 against ≈$22 actual. (a) Before restart, the ledger's EC2 start is set so that it counts 48 h (actual plus margin); the $45 cap and all other guards are unchanged. (b) The 14 unrun sessions (58–59 from block 5; 60–71, all of block 6) are run once each at their original condition, block label and New York clock time on Mon 2026-12-21 (60–71 at 04:00–07:40, 58–59 at 23:20 and 23:40); records carry `rescheduled: true` (`experiments/evidence/p3_1_reschedule_A4.json`). (c) Main analyses use all completed sessions; a sensitivity analysis repeats τ and the RQ1 endpoint on the on-schedule sessions only. The 5-day gap and the different weekday are reported as limitations. | 58 completed sessions (raw TTFT/E2E summaries were seen during monitoring; no analysis was run) |
