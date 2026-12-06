# Workload characterization report (Phase D)

Run 2026-12-06 00:08–00:44 UTC (19:08–19:44 EST) from the EC2 client. The stage is exploratory and descriptive, as pre-registered.

**Set-up.**
- 12 windows of 120 s: shapes W1–W6 × 2 reps, in seeded random order.
- Mean offered rate 8 RPS (0.5 × the 16 RPS operating level).
- max_tokens 1,024 for all requests.
- Short requests: 384 input tokens, about 96 output tokens. Long requests: about 1,810 input tokens, about 525 output tokens.

Shapes are defined in `REVISED_EXPERIMENT_PROTOCOL.md` §5. Data: `experiments/runs/capacity/capacity-phase-2/D/`.

## 1. Results (rep 1 / rep 2)

| Shape | Requests | In flight, mean / max | TTFT p50 (ms) | TTFT p95 | TTFT p99 | E2E p95 (ms) | 429 / 503 / transport | SLO met | Actual tokens/min | Nominal outstanding |
|---|---|---|---|---|---|---|---|---|---|---|
| W1 steady | 960 / 960 | 5.1 / 9, 5.1 / 7 | 275 / 288 | 382 / 395 | 620 / 509 | 814 / 804 | 0 / 0 / 0 | 99.9 / 99.9% | 230k | 7.1k |
| W2 Poisson | 950 / 942 | 5.1 / 14, 5.2 / 11 | 285 / 299 | 396 / 420 | 631 / 579 | 800 / 846 | 0 / 0 / 0 | 99.9 / 100% | 227k | 7.2k |
| W3 bursts (B = 13 per 15 s) | 957 / 968 | 5.2 / 17, 5.3 / 19 | 290 / 285 | 394 / 452 | 539 / 947 | 820 / 875 | 0 / 0 / 0 | 99.9 / 99.3% | 231k | 7.4k |
| W4 mixed, 20% long at random | 950 / 942 | 6.8 / 17, 6.5 / 16 | 291 / 292 | 481 / 437 | 734 / 545 | 1,690 / 1,679 | 0 / 0 / 0 | 99.7 / 100% | 404k | 12.8k |
| W5 sinusoid (2–14 RPS) | 964 / 941 | 5.2 / 15, 5.1 / 16 | 272 / 276 | 435 / 396 | 610 / 683 | 850 / 839 | 0 / 0 / 0 | 99.9 / 99.8% | 229k | 7.2k |
| W6 long requests clustered in time (3 s of every 15 s) | 960 / 960 | 6.9 / 15, 6.7 / 16 | 288 / 291 | 462 / 408 | 859 / 615 | 1,733 / 1,674 | 0 / 0 / 0 | 99.5 / 100% | 404k | 13.1k |

**Exploratory comparisons within windows** (p50/p95 TTFT in ms; not pre-registered):

| Comparison | Rep 1 | Rep 2 |
|---|---|---|
| W6: short requests in or just after a long cluster vs elsewhere | 282/433 vs 285/449 | 295/399 vs 283/403 |
| W3: requests inside a burst vs elsewhere | 291/368 vs 290/397 | 284/392 vs 285/461 |
| W4: TTFT of long vs short requests | 299/490 vs 288/469 | 304/472 vs 289/424 |
| Long requests, e2e p50/p95 (W4) | 1,567/1,986 | 1,560/1,866 |

## 2. Findings

1. **No provider errors** in 11,454 requests. Every window passed every client gate (dispatch lateness p99 ≤ 0.33 ms).
2. **Arrival shape barely changed provider latency at this load.** Median TTFT stayed within 272–299 ms across all shapes and reps. The differences between shapes are as large as the differences between reps of the same shape: rep-to-rep spread of TTFT p50 is up to 14 ms, of p95 up to 58 ms. Two reps cannot separate any shape effect of that size.
3. **The only systematic difference is in what is sent, not in how the provider handles it.** W4 and W6 contain long requests, so their e2e p95 is about 1.7 s instead of about 0.8 s and their actual token rate is 1.75× higher. **The TTFT of long requests (about 300 ms) equals that of short ones.** Prefill of about 1,800 tokens adds no visible time-to-first-token here.
4. **Clustering long requests in time (W6) did not slow the short requests arriving among them.** Neither did 13-request bursts (W3) slow the requests inside them.
5. **One tail observation:** W3 rep 2 had TTFT p99 of 947 ms and an SLO share of 99.3%, the lowest in D. The other W3 rep did not show it, and requests inside bursts were not slower than the rest. So it is not attributed to burstiness.
6. **Load is still far from every configured quota:** at most about 0.4M actual tokens per minute (5% of TPM) and at most 13k nominal outstanding tokens.

## 3. What this means

At realistic gateway rates (8 RPS mean, bursts up to about 3× the mean rate for half a second), the workload shape is not a meaningful source of provider-side pressure for Nova Micro in this account. A gateway admission policy that reacts to shape would have nothing to react to here.

This does not cover larger bursts, more long requests, other models, or other times of day. The extreme 1,000–1,700-request bursts of window 2 remain a separate characterization.
