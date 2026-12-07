# P3.0 pre-registration: 24-hour temporal-variability pilot

Registered 2026-12-06 (America/New_York) by local commit, before any P3 request was sent. The analysis code is `p3/analysis.py` at the registration commit; its tests are in `tests/test_p3.py`. The protocol is in `EXPERIMENT_PROTOCOL.md`.

This pilot is exploratory in scope: one model, one region, one 24-hour period. Its hypothesis tests are pre-specified so that P3.1 can be designed from honest effect sizes. None of its results is a claim of recurring daily structure.

## 1. Questions and hypotheses

Every hypothesis below is two-sided. No direction is assumed, and in particular "night is faster" is **not** assumed.

| RQ | Hypothesis (H1) | Null (H0) |
|---|---|---|
| RQ1 | Window-to-window variation of median fixed-load TTFT exceeds what sampling inside a window explains | All windows draw TTFT from one common distribution |
| RQ2 | SLO attainment at the fixed load varies between windows by more than sampling explains | Same as RQ1, for the per-request SLO indicator |
| RQ3 | Comparing two windows of the **same** configuration with common benchmark practice flags a "regression" more often than the nominal 5% | The false-flag rate is about 5% |
| RQ4 | A contemporaneous baseline probe lowers the false-flag rate without losing all power against a real regression | Calibration does not lower the false-flag rate |

## 2. Units and data

- **Unit of analysis:** the 30-minute measurement window. A window is analysed only if its status is `completed`. Missed, aborted and crashed windows are counted and reported, never imputed.
- **Phases:** in each window, the *baseline* phase (60 requests at 0.2 RPS) and the *fixed* phase (240 requests at 0.8 RPS) are summarised separately.
- **Request outcome:** TTFT, TPOT = (e2e − TTFT) / (output_tokens − 1), and e2e, all from successful requests. Error rates use sent requests as the denominator. Requests skipped by the concurrency cap are reported separately.

## 3. Primary analyses

**RQ1, homogeneity of window medians (primary endpoint: fixed-phase TTFT).**
- Statistic: the variance across windows of the per-window median TTFT.
- Null distribution: 5,000 resamples, each redrawing every window, at its own size, from the pooled requests of all windows. Windows are exchangeable under H0.
- p = (1 + #null ≥ observed) / (1 + 5,000).
- Reject H0 at α = 0.05.
- Effect size: the one-way intraclass correlation (ICC) of log TTFT, with a 95% window-bootstrap CI, plus the range and coefficient of variation of the window medians.
- The same test is repeated for the baseline phase and for TPOT (secondary).

**RQ2, SLO attainment.** The same homogeneity test on the per-request SLO indicator, using the mean as the window statistic. Also reported:
- the range of attainment and goodput across windows;
- the number of windows with any 429 or 503, and the totals.

**SLO (fixed now):** success, TTFT ≤ 1,000 ms, TPOT ≤ 10 ms and e2e ≤ 6,000 ms.

**RQ3, false regressions in A/A comparisons.** Every pair of completed windows (i < j) is one A/A comparison of an unchanged configuration, so every flag is false. The detectors are fixed now:

| Detector | Rule | Models |
|---|---|---|
| N1 | Mann–Whitney U on per-request fixed-phase TTFT, p < 0.05 | Common benchmark practice (requests treated as independent) |
| N2 | \|change of fixed-phase median\| > 5% | Threshold alerting |
| N3 | 95% bootstrap CI of log(median_j / median_i) excludes 0; requests resampled within each window, 1,000 draws | Uncertainty-aware but time-blind |

- **Endpoint:** the false-flag rate of each detector over all pairs, also split by pair separation: adjacent (30 min), 1–11.5 h, ≥ 12 h.
- **Reading:** "temporal variability causes false regressions" if the N3 false-flag rate exceeds 0.10, twice its nominal rate. Pairs share windows, so no p-value is attached to that rate. The rate is reported with the pair-separation split, and is descriptive.
- **Ranking reversals:** for true improvements of 2%, 5% and 10%, the share of ordered window pairs in which measuring A in window i and B in window j would show B as slower.

**RQ4, contemporaneous baseline calibration.**

| Detector | Rule |
|---|---|
| C1 | \|change of (fixed median / same-window baseline median)\| > 5% |
| C2 | 95% bootstrap CI of the difference-in-differences [log(fixed_j / base_j) − log(fixed_i / base_i)] excludes 0. All four medians are resampled within their own window and phase |

- **Endpoints:**
  1. The false-flag rate of C2 against N3.
  2. Power: the flag rate when a synthetic regression of 5%, 10% or 20% is applied to window j's fixed-phase TTFT. This injection on real data is labelled synthetic everywhere it appears.
- **Reading:** "baseline calibration helps" if C2's false-flag rate is lower than N3's by at least 0.05 absolute, **and** C2 keeps ≥ 50% power at a 20% regression.

**Design note.** Treating a 60-request baseline median as exact (a calibrated rank test) gave 37–52% false flags on synthetic data even without any temporal variation. That variant was therefore dropped before registration, and C2 carries the baseline's sampling uncertainty instead. On synthetic data with no temporal effect, C2's false-flag rate was 8%, slightly above nominal because percentile bootstrap intervals for a median of 60 are slightly anti-conservative. That rate is the reference for interpreting real data.

## 4. Secondary and descriptive analyses

**Daytime against night-time.**
- Daytime is window starts from 09:00 to 20:59 America/New_York; night is 21:00 to 08:59. These are fixed calendar labels, not a claim about traffic.
- Statistic: the difference in mean window-median TTFT.
- p-value from all 48 circular shifts of the day/night labels, which keeps the autocorrelation of both series.
- With one 24-hour period split 12 h/12 h, the smallest attainable two-sided p is 2/48 ≈ 0.042. This test therefore cannot give strong evidence from one day. It is reported as descriptive.
- **No claim of daily periodicity is made from P3.0.**

**Other descriptive analyses.**
- **Autocorrelation:** the ACF of window medians at lags 1–12 (30 min to 6 h), the ±1.96/√n band, and the Ljung–Box Q(12).
- **Baseline against fixed load:** Spearman correlation of the window medians, with a circular-shift p.
- **Error clustering:** errors per window and their dispersion index.
- **Possible confounders**, each correlated with the fixed-phase window median by Spearman with a circular-shift p:
  - mean output tokens;
  - cache tokens;
  - client CPU;
  - dispatch-lag p99.

  The actual execution region is not observable from the client: CloudTrail `ConverseStream` events carry no inference region (checked 2026-12-06). It is recorded as unobserved.
- **Tail percentiles:** a per-window p99 rests on 60 or 240 samples, so it is descriptive only, and every summary flags it so (`p99_descriptive_only`). Medians and p95 carry distribution-free order-statistic 95% CIs.

## 5. What will not be claimed

- Nothing about other customers' traffic, AWS scheduling, routing or capacity decisions. Client-side latency cannot identify them.
- No recurring time-of-day pattern from a single day.
- Nothing about other models, regions or service tiers.

## 6. Freeze rules (calibration, before the campaign)

Calibration (176 requests) freezes the workload when all of these hold:
- mean input tokens are between 900 and 1,100;
- output p95 ≤ 800 tokens (0.8 × max_tokens);
- no request stopped on `max_tokens`;
- at the candidate fixed rate, dispatch lag p99 ≤ 50 ms, with no transport errors and no requests skipped by the concurrency cap.

If any check fails, `padding_sentences` or `points` (or, for a client-gate failure, the cause) is changed once, and the change is recorded below before calibrating again. The campaign refuses to start unless the workload and window settings hash to the calibrated value.

## 7. Amendments

| Time (America/New_York) | Change | Data seen |
|---|---|---|
| 2026-12-06 08:45 | Owner approval (B1–B4). Added before any data: (a) per-window calendar fields (weekday and weekend flag, local and UTC); (b) a `calendar` section in the analysis tabulating windows by weekday × day/night. The campaign starts Sunday and ends Monday, so time-of-day and day-of-week are fully confounded; any day/night difference is reported as "day/night or Sunday/Monday", never as a time-of-day effect. (c) `raw_vs_adjusted`: raw log fixed-phase median and baseline-adjusted log ratio (fixed − baseline, same window) are both reported; neither is preferred a priori. (d) 0.8 RPS is a measurement load, not a near-saturation point; no capacity claim is made. No statistical significance or recurring daily periodicity is claimed from one day; variability is not attributed to AWS scheduling or other customers. | none (no P3 request sent) |
| 2026-12-07 10:00 | **Post-data record (not a change to the analysis plan).** (a) Protocol deviation: other Bedrock traffic in the account during 19 of 48 windows (RAGFailBench); a post-hoc analysis, labelled as such, was added (`account_other_traffic_post_hoc`). (b) Bug fix: Spearman now returns "not applicable" for constant input and averages tied ranks; only the cache-token confounder (constant 0) changed. | all 48 windows |
