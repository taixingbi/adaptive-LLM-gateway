# E1-D: Dose-response characterization, protocol

Status: prepared OFFLINE. Not approved and not in the current approval scope. Gate: E1-R analyzed (§5).
Config: `experiments/configs/capacity_e1d.yaml`. Schedule: `python -m slc.capacity.designs e1d`.
Analysis: `analysis.e1d_analyze`. Figures: `figures.e1d_all` (the six plots required below).

## 1. Questions

Is the provider capacity-503 probability better explained by:

- (a) max_tokens per request alone,
- (b) the number of requests in flight together alone,
- (c) the aggregate nominal reservation, Σ(input + max_tokens), or
- (d) max_tokens and concurrency with an interaction?

Dose-response shapes will not be used to infer how AWS allocates resources internally.

## 2. Treatments

**Grid** (20 cells): max_tokens {128, 1,024, 4,096, 8,192, 10,000} × concurrency {100, 500, 1,000, 1,700}.
- 1,700 is the largest burst that met the dispatch rule in S3b; 2,500 failed it.
- With warm-ups, n = 1,700 uses 3,400 of the 4,000 RPM.

**Iso-reservation cells:** these have nearly equal aggregate nominal reservation but different per-request max_tokens and concurrency. They separate (a) and (b) from (c).

| Target nominal reservation | (n, max_tokens) cells | Aggregate nominal |
|---|---|---|
| 4.48M (0.56× TPM) | (448, 9,600), (1,000, 4,096) [grid], (1,700, 2,240) | 4.47M, 4.48M, 4.46M |
| 8.96M (1.12× TPM) | (896, 9,600), (1,100, 7,744), (1,700, 4,864) | 8.95M, 8.94M, 8.92M |

That gives 25 cells × 4 replicates = 100 trials, randomized within each replicate (seed 20261208). Everything else is as in E1-R: same prompt, decoding, dispatcher and warm-ups, and the same validity rule.

**Resolution warning.** At n = 100, four replicates give only 400 requests per cell. A 0.5% rate would yield about 2 events, and zero events bound the rate only below about 0.75% (rule of three). Low-concurrency cells are therefore weakly informative by design.

## 3. Analysis

1. **Per cell:** pooled capacity-503 share, trials with any 503, and a paired-cluster bootstrap CI over replicates.
2. **Model comparison:** binomial logistic models on trial-level counts.
   - The candidates are (a) log max_tokens, (b) log n, (c) log nominal, (a)+(b), and (a)×(b).
   - Ranked by leave-one-replicate-out predictive log-likelihood. With clustered errors, in-sample AIC would favour complex models too readily.
   - The quasi-dispersion of each model is reported. A dispersion far above 1 means trial-level episodes dominate and every model is approximate.
3. **Iso-reservation test:**
   - Within each iso set and replicate, compute the Spearman correlation between max_tokens and the 503 share.
   - Sign-consistency across the 8 (set × replicate) values, using the exact sign test.
   - If the 503 share rises with max_tokens at equal aggregate reservation, (c) alone is insufficient. If it is flat, (c) is not contradicted.
4. **Secondary:** TTFT by treatment, and actual consumption.

**Required figures** (`experiments/plots/capacity/e1d_*.png`):
1. max_tokens vs 503 rate
2. concurrency vs 503 rate
3. nominal reservation vs 503 rate, with iso cells marked
4. max_tokens × concurrency heat map
5. actual tokens consumed vs 503 rate
6. TTFT by treatment

The plotting and analysis code is tested on synthetic data (`tests/test_capacity.py`). Synthetic figures say SYNTHETIC in the title and are never written under `experiments/plots/capacity/` by the tests.

## 4. Budget (`python -m slc.capacity.budget`)

100 trials, 178,752 requests including warm-ups, 43.3M tokens, $2.46, about 4.2 h. Peak 3,400 requests per minute.

## 5. Gate

| E1-R result | E1-D plan |
|---|---|
| Replicated | Full E1-D as above, after a new budget approval |
| Trend significant but R3 − R1 not | Full E1-D (the dose-response itself is the question) |
| Not replicated | Reduced E1-D only: n ∈ {1,000, 1,700} × max_tokens ∈ {128, 10,000}, 4 replicates. Run only if a reviewer needs it; otherwise stop |
| Practically null | Do not run |
