# Revised pre-registration: realistic gateway workloads (capacity phase 2)

Registered 2026-12-05 18:52 EST (23:52 UTC) by local commit, before any phase-2 request was sent. Analysis code: `slc/capacity/realistic_analysis.py`, frozen at the registration commit (tests: `tests/test_realistic.py`). Protocol: `REVISED_EXPERIMENT_PROTOCOL.md`.

Window-2 and phase-1 data are not used to test any hypothesis here and are not pooled with phase-2 data.

## 1. Status of each stage

| Stage | Status | Inference |
|---|---|---|
| Smoke, C (calibration) | Operational | Descriptive. The gates in the protocol decide advancement |
| D (workload shapes) | Exploratory characterization | Descriptive: per-shape values for 2 reps, no hypothesis tests |
| **E (reservation sensitivity)** | **Confirmatory** | H-E below |
| **F (cross-client interference)** | **Confirmatory** | H-F below |
| G (observability) | Exploratory | Descriptive |

## 2. H-E: does max_tokens change provider behaviour under realistic load?

**Design.**
- Units: 8 blocks × 3 arms (R1 = 128, R2 = 4,096, R3 = 10,000), each a 90 s window at the calibrated operating level (≤ 16 RPS).
- All three arms in a block get the identical arrival times and prompts.
- Arm order is random within each block (seed 20261209).
- The unit of analysis is the window. Requests are never treated as independent.

**Primary endpoints** (R3 − R1, paired by block):
1. **Provider error share:** HTTP 503 + 429 + other provider errors, divided by offered requests. Transport errors stay in the denominator but are not counted as provider errors.
2. **Median TTFT** of successful requests in the window (ms).

**Test.**
- Two-sided exact sign-flip randomization test of the mean paired difference: 2⁸ = 256 sign patterns, so the smallest attainable p is 0.0078.
- Holm correction across the two endpoints, family-wise α = 0.05.
- 95% t interval for the mean difference.

**Reading** (each endpoint separately):
- **Difference:** Holm rejects.
- **Equivalent:** the 95% CI lies inside the margin. For errors the margin is ±0.2 percentage points. For TTFT it is ±5% of the median R1 window TTFT.
- **Inconclusive:** neither.

A negative result (equivalence) is a valid outcome and is reported as such.

**Secondary**, reported for R3−R1, R2−R1 and R3−R2, all without multiplicity claims:
- TTFT p95/p99;
- e2e p50/p95;
- success throughput (RPS);
- SLO goodput (RPS);
- any-503 share and 429 share;
- mean output tokens.

**Also reported per arm:**
- time-averaged nominal outstanding reservation, against estimated actual consumption;
- max_tokens stop share. If R1 truncates more than 1% of answers, that is reported as a deviation from the "matched output" condition. Phase-1 data showed 0.04%.

**Validity (outcome-blind, never reads latency or provider errors).** A window is invalid if any of these hold:
- not every scheduled request was dispatched;
- client transport errors > 1%;
- dispatch lateness p99 > 100 ms.

An invalid window drops its whole block. There are no replacement blocks. If fewer than 6 valid blocks remain, H-E is reported as *not evaluable*.

## 3. H-F: does an independent client's background demand affect a foreground client?

**Design.**
- A: open-loop Poisson at 4 RPS, short prompts, max_tokens 128, its own OS process and connection pool. A only receives its own schedule.
- B: an independent process under B0 (none), B1 (4 RPS, max_tokens 1,024), B2 (12 RPS, max_tokens 10,000) or B3 (piecewise 0–12 RPS, mixed max_tokens).
- 8 reps × 4 conditions, 90 s windows. A's schedule is identical across the four conditions of a rep.
- Rep 1 runs in increasing order (safety ramp); reps 2–8 are randomized (seed 20261210).

**Primary endpoints** (A only, B2 − B0, paired by rep):
1. A's median TTFT.
2. A's provider error share.

Test, Holm correction, margins and reading are as in H-E, with B0 in the role of R1.

**Secondary:**
- A's TTFT p95/p99, e2e p50/p95, error share, SLO goodput and success throughput for B1 − B0 and B3 − B0;
- B's own rates and errors (descriptive);
- exploratory within-window analysis: A's per-second TTFT against B's in-flight count.

**Interpretation rule.** Cross-client interference is claimed only if A's measurements show a Holm-significant difference.

If A sees 429s while the account is under its RPM and TPM quotas, that is reported as unexplained, not as interference. Aggregate demand stays at or below 16 RPS (≤ 24% of RPM, about 6% of TPM), so ordinary quota contention is not expected. A 429 whose message says "too many tokens" or "too many requests" counts as quota contention.

Validity is as in H-E, applied to A's windows. If fewer than 6 valid reps remain, H-F is not evaluable.

## 4. SLO used for goodput (fixed now)

- **Short request:** success, TTFT ≤ 1,000 ms and e2e ≤ 4,000 ms.
- **Long request:** success, TTFT ≤ 2,000 ms and e2e ≤ 15,000 ms.

SLO goodput is SLO-met requests per second of window. The full latency distributions are reported as well, so other SLOs can be read off.

## 5. Calibration-dependent quantities (fixed rules, values from C)

- **Operating level:** the highest ladder level (1, 2, 4, 8, 12, 16 RPS) whose window passed every client and provider gate, reading the ladder in order and stopping at the first failure.
- **Burst size for W3:** ceil(operating RPS × e2e p95 at the operating level), capped at 75% of one 15 s period's mean arrivals.
- **F background rates** are scaled down if the operating level is below 16 RPS.

## 6. What would change the plan

- **A stage preflight fails** (quota changes, insufficient headroom): the stage waits. The margin is not relaxed.
- **A hard stop or overload stop:** the stage ends, it is recorded, and nothing is rerun without a dated amendment below.
- **Any deviation:** recorded in the amendments table with its time, before the affected data are analysed.

## 7. Amendments

| UTC | Change | Data seen at the time |
|---|---|---|
| 2026-12-06 00:15 | Analysis only: added `in_flight_mean_dispatch`, the exact time-average of requests in flight from request timestamps. The sampled `in_flight_mean` also counts the idle lead time before t0. Summaries are rebuilt from the raw files. No endpoint, test, margin or validity rule changed | Calibration (C) only. No D/E/F data |
