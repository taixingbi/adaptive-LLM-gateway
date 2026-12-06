# Load calibration report (Phase C)

Run 2026-12-05 23:56 – 2026-12-06 00:07 UTC (18:56–19:07 EST) from the EC2 client.

**Workload.**
- Open-loop Poisson arrivals.
- Short prompts: 384 input tokens, about 96 output tokens.
- max_tokens 1,024, temperature 0.
- `us.amazon.nova-micro-v1:0` from source region us-east-1.

**Gates** are in `REVISED_EXPERIMENT_PROTOCOL.md` §6. Data: `experiments/runs/capacity/capacity-phase-2/C/`. Summaries are rebuilt from the raw files by `realistic_analysis.load_windows`.

## 1. Results

| Level (RPS) | Window | Requests | Achieved RPS | In flight, mean / max | TTFT p50 / p95 / p99 (ms) | E2E p50 / p95 / p99 (ms) | 429 / 503 / transport | SLO met | Actual tokens/min | Nominal outstanding (tokens) | Lateness p99 (ms) | Gate |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 60 s | 48 | 0.80 | 0.55 / 4 | 330 / 422 / 488 | 652 / 835 / 877 | 0 / 0 / 0 | 100% | 23k | 784 | 0.43 | pass |
| 2 | 60 s | 122 | 2.03 | 1.39 / 4 | 315 / 392 / 410 | 658 / 787 / 909 | 0 / 0 / 0 | 100% | 58k | 1.9k | 0.30 | pass |
| 4 | 60 s | 257 | 4.28 | 2.82 / 8 | 306 / 418 / 692 | 659 / 838 / 999 | 0 / 0 / 0 | 100% | 123k | 4.0k | 0.31 | pass |
| 8 | 60 s | 515 | 8.58 | 5.68 / 12 | 304 / 408 / 692 | 647 / 840 / 1,045 | 0 / 0 / 0 | 100% | 247k | 7.9k | 0.29 | pass |
| 12 | 90 s | 1,059 | 11.77 | 7.50 / 16 | 294 / 375 / 500 | 634 / 783 / 915 | 0 / 0 / 0 | 99.8% | 339k | 10.5k | 0.31 | pass |
| 16 | 90 s | 1,397 | 15.52 | 9.90 / 20 | 277 / 391 / 562 | 625 / 810 / 984 | 0 / 0 / 0 | 100% | 447k | 13.9k | 0.35 | pass |

*Notes on the columns:*
- Achieved RPS differs from the nominal level only because a Poisson window's request count is random; every scheduled request was dispatched.
- In-flight mean is the exact time-average over the dispatch span, from request timestamps. It equals Little's law (achieved RPS × mean e2e) to within 0.04.
- Nominal outstanding is the time-average of (input + max_tokens) over requests in flight.
- At 12 RPS, 2 requests missed the SLO, on e2e.

## 2. Findings

1. **Every level passed every gate.** The operating level is therefore **16 RPS**, the provisional reference; the ladder was not extended beyond it. This shows that 16 RPS is comfortable for this client and account at this time of day. It says nothing about the provider's capacity limit, which was not approached.
2. **Latency did not rise with load from 1 to 16 RPS. Median TTFT fell slightly**, from 330 to 277 ms. Possible reasons include warmer connections, more reuse, or provider-side batching; this design cannot tell which. Tail latency (p99 TTFT 410–692 ms) shows no trend.
3. **Load stayed far below the quotas.** At 16 RPS: 931 RPM (23% of 4,000 RPM), 0.45M actual tokens per minute (5.6% of the 8M TPM quota), and about 14k nominal outstanding tokens (0.2% of 8M).
4. **No provider errors** in 3,398 requests. The 95% upper bound by the rule of three is 0.09%.
5. **Concurrency at a realistic load is small:** about 10 requests in flight at 16 RPS, against 1,521 simultaneous in the phase-1 bursts. That is why W3 bursts use the derived size B = ceil(16 × 0.81 s) = **13**, not 1,000–1,521.

## 3. Values fixed for later stages (`C/calibration.json`)

| Quantity | Value | Rule |
|---|---|---|
| Operating level | 16 RPS | Highest level passing every gate |
| E2E p95 at the operating level | 0.810 s | Measured |
| W3 burst size | 13 | ceil(16 × 0.810) |
| D mean rate | 8 RPS | 0.5 × operating |
| E arrival rate | 16 RPS | Operating |
| F aggregate peak | A 4 + B ≤ 12 = 16 RPS | Not scaled (operating level is 16) |
