# P3.0 report: 24-hour temporal-variability pilot

**Status: complete.** All 48 windows ran, from 2026-12-06 09:30 to 2026-12-07 09:12 America/New_York (Sunday into Monday). The data is verified and preserved, and the EC2 resources are torn down. This is a **single-day pilot**: every result below describes this one run of one model in one region. None of it is evidence of a recurring daily pattern, and none of it says anything about AWS scheduling or other customers.

Pre-registration: `PREREGISTRATION.md`, tag `prereg/p3-0-20261206`, with the amendment of 2026-12-06 08:45, made before any data. Analysis output: `experiments/summaries/p3_0_analysis.json`. Figures: `experiments/plots/p3_0_fig1`–`fig8`. Raw data: `experiments/runs/p3_0_24h/` (read-only, not in Git). Manifest: `experiments/evidence/p3_0_manifest.json` (250 files, SHA-256).

## 1. Execution

| Item | Result |
|---|---|
| Owner approval | 2026-12-06, decisions B1–B4. Caps: $10, 30M tokens per UTC day, 50,000 requests, 24 h |
| Client | EC2 c7g.medium, us-east-1, least-privilege role `slc-capacity-ec2-client` (re-created with the same policy, deleted afterwards). No keys on the host. Clock synced by chrony (offset < 1 µs) |
| Calibration | 08:49–08:55 ET, 176 requests. Froze on the first attempt: input 1,010 tokens (constant), output median 408 and p95 441 tokens, no stop on `max_tokens`, 0 errors, dispatch-lag p99 0.16 ms. Frozen hash `771386…bd1bc` |
| Windows | 48 scheduled, **48 completed**: 0 missed, aborted or crashed. First window at 09:30 ET, not 09:00, because the runner requires 10 min of lead time |
| Requests | 14,576 (176 calibration + 48 × 300). **0 failed**: 0 HTTP 429, 0 HTTP 503, 0 transport errors, 0 timeouts, 0 skipped by the concurrency cap. Plus 96 zero-token warm-up calls (ValidationException, not billed) |
| Tokens | 14.68M input + 5.73M output = 20.41M. UTC 12-06: 8.22M; UTC 12-07: 12.19M (cap 30M each) |
| Cost | Bedrock $1.316 + CloudWatch about $0.01 + EC2 about $1.07 (24.7 h instance and public IPv4, plus EBS) = **about $2.40** of the $10 cap |
| Data integrity | SHA-256 identical on EC2 and the Mac for all 250 files before teardown. CloudWatch counts exactly 302 invocations per window (300 requests + 2 warm-up calls) for this model in all 48 windows |

**Instrumentation check.**
- Client TTFT is always between 0 and e2e.
- Client e2e exceeds Bedrock's own `latencyMs` by a median of 3.7 ms (p95 4.8 ms), identical in the high- and low-latency periods.
- Per-window client TTFT tracks CloudWatch's server-side `TimeToFirstToken` with correlation 1.000 and an offset of 3.6 ± 0.4 ms.
- Client CPU stayed at about 0.4% of one core, and dispatch-lag p99 stayed at or below 0.28 ms in every window (Fig. 8).
- **So the variation measured below is in the provider-side latency, not the client or its network.**

## 2. Deviations and incidents

1. **Other Bedrock traffic in the account (protocol deviation).**
   - **The preflight condition.** It required no other Bedrock traffic in the 3 h before the start, and that held at 08:55 ET. The two Claude sessions reachable by message confirmed they would send none.
   - **What CloudWatch shows.** About 71,700 invocations of 11 other models were sent during the campaign (deepseek-v3.2, gpt-oss-120b, gemma-3, mistral-large-3, glm-4.7, llama-3.3-70b and others).
   - **The sources, from CloudTrail.** The RAGFailBench project's instance role `ragfailbench-p3-rl-instance` (EC2 i-0e1e3e92848e9ddbb) from Sunday afternoon, and ResearchAdmin from the owner's IP around 07:00 ET Monday.
   - **Overlap with our windows.** This traffic overlapped 19 of 48 windows (10.2M tokens inside our window intervals). None of it used Nova Micro, and our requests saw no 429s.
   - **Post-hoc analysis (not pre-registered).** Windows with other traffic had a *lower* fixed-phase median TTFT: 298 ms against 332 ms without, Spearman −0.52, circular-shift p = 0.042, the smallest p this test can give. This is because the heavy bursts fell in the overnight low-latency period. Within that period alone (windows 27–46), the medians were 292 ms with other traffic and 300 ms without.
   - **Conclusion.** There is no sign the other traffic slowed this model. Same-account traffic on other models can't be ruled out as an influence, but it doesn't account for the pattern below.
2. **The Mac rebooted at 02:58 ET Monday** after a hardware watchdog reset (`panic-base+socd…`).
   - The campaign runs on EC2 and was unaffected.
   - The Mac-side 20-minute copies and the watcher paused from 02:58 to 07:09. Everything was re-copied at 07:09, and the final SHA-256 check covers all files.
3. **The watcher's liveness test was ineffective.** Its `pgrep` matched its own SSH command line, so it could never report the runner as dead. The window-status and completion checks worked. No data was affected.
4. **Analysis code fix after data collection.**
   - The Spearman helper gave a spurious value for a constant series: cache tokens were 0 in every window.
   - The fix returns "not applicable" for constant input and averages tied ranks.
   - It changes only the cache-token confounder row, and a test was added for it.
   - Layout-only fixes to Figs. 1, 2 and 8: legend headroom and night shading in Fig. 8.

## 3. Results by research question

### RQ1: does fixed-load TTFT vary between windows more than sampling explains? **Yes (H0 rejected).**

| Phase | Window medians: range | Coefficient of variation | Homogeneity: variance ratio, p | ICC of log TTFT [95% CI] | ACF lags 1–4 (band ±0.28) |
|---|---|---|---|---|---|
| Fixed, 0.8 RPS (primary) | 284–349 ms | 6.4% | 33.9, p = 0.0002 (the smallest p with 5,000 resamples) | 0.118 [0.090, 0.141] | 0.91, 0.85, 0.78, 0.69; Ljung–Box p < 1e-13 |
| Baseline, 0.2 RPS | 296–439 ms | 13.1% | 9.4, p = 0.0002 | 0.208 [0.160, 0.248] | 0.88, 0.86, 0.81, 0.73 |
| TPOT, fixed | about 2.3–2.9 ms | — | 32.1, p = 0.0002 | — | — |

**Shape (descriptive, Figs. 1, 2 and 7).** The variation isn't noise around a constant. Fixed-phase median TTFT:
- 320 ms for windows 0–5 (Sun 09:30–12:00);
- 336 ms for windows 6–25 (Sun 12:30–22:00);
- a drop at about 22:30 ET Sunday (window 26: 307 ms);
- 295 ms for windows 27–46 (Sun 23:00 – Mon 08:30);
- 322 ms for window 47 (Mon 09:00).

TPOT and e2e follow the same course: e2e median about 1,430 ms before the drop and about 1,256 ms after. Per-window p95 fell more than the median: about 480–580 ms before, about 330–440 ms after.

**Pre-registered day/night contrast (09:00–20:59 ET against 21:00–08:59).**
- Fixed phase: daytime mean of window medians 332 ms, night 300 ms, difference 32 ms, circular-shift p = 0.25.
- Baseline phase: difference 76 ms, p = 0.25.
- The fixed 21:00 boundary falls about 1.5 h before the observed drop, and the series is strongly autocorrelated. Shifted labels therefore often separate the series as well as the true ones, and the contrast isn't distinguishable from a shifted labelling.
- Reported as descriptive, as pre-registered.

**What can't be said from this run.**
- The low-latency period is Sunday night into Monday morning, so time of day and day of week are completely confounded (`calendar`: 23 Sunday-day, 6 Sunday-night, 18 Monday-night, 1 Monday-day windows).
- With one day there's no evidence the pattern recurs.
- Client-side and CloudWatch latency can't identify the cause: load on shared capacity, routing, fleet changes or anything else.

### RQ2: does SLO attainment vary? **Not detectably (H0 not rejected).**
- Fixed-phase attainment was 98.75–100% per window (mean 99.8%), with homogeneity p = 0.067. Goodput was 0.79–0.80 RPS. There were 0 errors of any kind.
- The SLO (TTFT ≤ 1 s, TPOT ≤ 10 ms, e2e ≤ 6 s) is far from binding at 0.8 RPS. The 35 requests over 1 s TTFT (maximum 1.94 s) are scattered.
- 0.8 RPS is a measurement load, not a capacity point, so **no capacity claim is made**.

### RQ3: do A/A comparisons give false regressions? **Yes, at high rates.**

There are 1,128 window pairs of the unchanged configuration, so every flag is false. Pairs share windows, so these rates are descriptive.

| Detector | All pairs | Adjacent (30 min) | 1–11.5 h apart | ≥ 12 h apart |
|---|---|---|---|---|
| N1 Mann–Whitney on requests, p < 0.05 | **76%** | 30% | 71% | 97% |
| N2 \|Δ median\| > 5% | **57%** | 6% | 49% | 84% |
| N3 bootstrap CI of the median ratio | **74%** | 23% | 68% | 97% |

- The pre-registered reading ("temporal variability causes false regressions" if N3 > 0.10) is met by a factor of 7.
- **Ranking reversals.** A true improvement of 2%, 5% or 10%, measured in two different windows, would appear as a slowdown in 39%, 28% or 17% of ordered window pairs.

### RQ4: does a same-window baseline probe help? **It helps, but it isn't enough.**

| Detector | False flags, all pairs | Adjacent | 1–11.5 h | ≥ 12 h | Flag rate with a synthetic +5% / +10% / +20% regression |
|---|---|---|---|---|---|
| N3 (uncalibrated) | 74% | 23% | 68% | 97% | 85% / 80% / 93% |
| C1 ratio change > 5% | 64% | 28% | 55% | 93% | 73% / 89% / 100% |
| C2 difference-in-differences | **39%** | **0%** | 31% | 66% | 53% / 66% / 90% |

- **The pre-registered criterion is met.** C2 is 0.35 below N3 (the threshold was 0.05), and its power at +20% is 0.90 (the threshold was 0.50).
- **C2 is still well above nominal.** It flags 39% of A/A pairs against the 8% expected from the synthetic null. The reason: the baseline probe doesn't track the fixed load proportionally.
  - Daytime fixed/baseline ratio: 0.83. Night: 0.92.
  - The log ratio varies more across windows than raw log TTFT does: SD 0.074 against 0.064.
- **Raw against baseline-adjusted.** Both vary, both are strongly autocorrelated (ACF lag 1: 0.91 raw, 0.80 adjusted), and the day/night contrast reverses sign after adjustment. The adjustment removes the shared level shift but adds the probe's own time-varying excess, so neither series is preferred.
- **The "power" figures contain false flags.** Under the A/A rates above, a detector's rate on injected regressions includes flags it would have raised anyway. N3 at 85% for +5% is mostly false flags. C2 detects reliably only when the two windows are adjacent: 0% false flags, and 85% power at +20% for adjacent pairs.

### Other pre-registered descriptive results
- **Baseline against fixed:** window medians move together (Spearman 0.88, circular-shift p = 0.021).
- **Confounders, Spearman with the fixed median:**
  - Mean output tokens: −0.49, p = 0.042, the smallest p this test can give. The range is only 387–399 tokens (< 3%). TTFT is measured before output length is known, so this reads as both reflecting the same provider-side state.
  - Client CPU: −0.19, p = 0.40.
  - Dispatch-lag p99: −0.06, p = 0.60.
  - Cache tokens: 0 in every window, not applicable.
- **Output determinism:** at temperature 0, one prompt produced 55–109 distinct output lengths over the day, so generation isn't deterministic at the token level. This is why output length is recorded per request.
- **Execution region:** not observable (CloudTrail `ConverseStream` carries none). Recorded as unobserved.

## 4. What P3.0 supports and what it doesn't

**Supported (this run):**
- Nova Micro's latency, measured from a stable client in us-east-1, changed by about 12–14% in median and about 30% in p95 within one day, in a smooth, persistent way.
- The change is on the provider side.
- At this measurement load it didn't affect errors or SLO attainment.
- A single-window A/A comparison with common detectors gives false regressions in most window pairs.
- A same-window baseline reduces but doesn't remove this. The safe use is **adjacent-window comparison with a difference-in-differences test**.

**Not supported:**
- any daily periodicity;
- any time-of-day effect separate from Sunday/Monday;
- any cause (AWS scheduling, routing, other customers' load);
- any statement about other models, regions or service tiers;
- any capacity statement.

## 5. Paper recommendation

**P3.0 isn't enough for a paper on its own:** it is one day, one model, one region, it has a weekday confound, and it has a traffic deviation. But it shows that the effect is real and large compared with typical regression thresholds, and that the pipeline works at about $2.40 a day.

**Recommended next step: P3.1**, using the prepared protocol and not executed without approval.
- 7 consecutive days, so every weekday and the weekend are covered; this separates time of day from day of week and allows a periodicity test.
- Two or three models.
- A hard no-other-traffic rule for the whole account, checked every window. Better, a dedicated account or a CloudWatch alarm on account-level invocations.

At the P3.0 rate, P3.1 costs about $17 per model-week, so it would need a new budget approval.

**The publishable contribution** is the benchmarking-methodology result (RQ3/RQ4): on a black-box LLM API, A/A false-regression rates are 57–76% for common practice, and adjacent-window difference-in-differences with a contemporaneous probe is a practical remedy. Its natural home is a performance-engineering or ML-systems benchmarking venue, as a short paper once P3.1 confirms it across days and models.

## 6. Files

| Path | Content |
|---|---|
| `experiments/runs/p3_0_24h/` | Raw per-request events, 1 s client samples, window metadata, CloudWatch per window, ledger, calibration, logs (read-only, git-ignored) |
| `experiments/evidence/p3_0_manifest.json` | SHA-256 of every raw file, verified identical on EC2 and the Mac |
| `experiments/summaries/p3_0_analysis.json` | Every number in this report (key `account_other_traffic_post_hoc` is post hoc) |
| `experiments/plots/p3_0_fig1`–`fig8` | Figures from real data only |
