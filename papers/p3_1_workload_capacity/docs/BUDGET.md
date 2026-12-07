# P3.1 budget (proposed; needs owner approval)

All figures are computed by `python -m p31.budget` from `configs/p3_1.yaml`, using target token counts. The **worst case** assumes:
- every output reaches max_tokens;
- every workload needs its A0 adjustment;
- every sweep climbs to the ceiling and then needs a midpoint plus four confirmations there.

## 1. Verified inputs (read-only, 2026-12-07)

| Item | Value | Source |
|---|---|---|
| TPM, Nova Micro cross-region | 8,000,000 (adjustable; **not** to be raised) | Service Quotas L-DC7FF66C |
| RPM, Nova Micro cross-region | 4,000 (not adjustable) | L-3F110E0F |
| Tokens per day, Nova Micro | 5.76B (not adjustable) | L-D2912E70 |
| **Cross-model tokens per day** | **150M (not adjustable): the binding limit** | L-E3F10727 |
| Price, Nova Micro | $0.035 per M input, $0.14 per M output | AWS Price List, verified 2026-12-06 |
| EC2 c7g.xlarge | $0.145/h + public IPv4 $0.005/h; EBS gp3 30 GB at $0.08 per GB-month | AWS Price List, verified 2026-12-07 |
| CloudWatch GetMetricData | $0.01 per 1,000 metrics | P3.0 |
| Account usage, last 24 h | 43.6M tokens. Mostly RAGFailBench, which was still active until about 08:38 ET 2026-12-07, plus P3.0 | CloudWatch |

**Daily guard:** the account's rolling-24 h usage plus the next unit's worst case must stay ≤ 130M (150M minus 20M headroom).

## 2. Calibration (A0 + sweep), separately

| Day | Workloads | Requests (worst) | Tokens, expected / worst | Bedrock, expected / worst | Duration |
|---|---|---|---|---|---|
| 1 | W1, W2 | 40,074 | 43.5M / 75.6M | $1.85 / $3.72 | about 1.7 h |
| 2, ≥ 24 h later | W3, W4 | 36,870 | 54.5M / 107.8M | $4.28 / $9.58 | about 1.7 h |
| **Total** | | **76,944** | **98.0M / 183.3M** | **$6.14 / $13.30** | |

One day can't hold all four sweeps: 183M worst case is more than 130M.

## 3. Campaign scenarios (depend on the measured C_ref)

M is the common measurement duration that the freeze rule solves for.

| Capacity found | Mode | M | Requests | Tokens, expected / worst | Worst per rolling 24 h | Bedrock, expected / worst |
|---|---|---|---|---|---|---|
| C_ref = quota-safe ceiling (no boundary) | one_day (24 h) | **infeasible** (needs < 30 s) | 58,254 at 30 s | 124.2M / 142.1M | 142.1M > 115M | $7.70 / $10.21 |
| C_ref = ceiling | **two_day (48 h)** | **50 s** | 89,088 | 188.2M / 215.6M | 107.8M | $11.72 / $15.55 |
| C_ref = ceiling | fixed_load (24 h, 0.425 × C_ref) | 60 s | 46,872 | 100.5M / 114.9M | 114.9M | $6.22 / $8.24 |
| C_ref = 50% of ceiling | one_day | 50 s | 46,674 | 100.1M / 114.5M | 114.5M | $6.19 / $8.21 |
| C_ref = 30% of ceiling | one_day | 85 s | 45,918 | 98.5M / 112.6M | 112.6M | $6.10 / $8.07 |

Absolute rates in the two_day-at-ceiling case (RPS):

| Load | W1 | W2 | W3 | W4 |
|---|---|---|---|---|
| Light | 10.67 | 5.01 | 10.67 | 3.88 |
| Medium | 32.0 | 15.04 | 32.0 | 11.64 |
| Heavy | 48.0 | 22.56 | 48.0 | 17.45 |

## 4. Infrastructure

| Mode | EC2 running | Wall time incl. two stopped 24 h waits | EC2 + EBS |
|---|---|---|---|
| one_day | 30.4 h | 78 h | $4.81 |
| two_day | 54.4 h | 102 h | $8.49 |

CloudWatch reads cost about $0.08.

## 5. Total and proposed caps

**Worst case overall: about $37.42.** That is calibration $13.30, plus the most expensive campaign scenario $15.55, plus two_day EC2 $8.49, plus CloudWatch.

| Cap (proposed) | Value | Why |
|---|---|---|
| Cost, everything included | **$45** | worst case $37.42 plus margin |
| Own tokens per UTC day | 120M | below the 130M account guard |
| Requests, total | 400,000 | worst case about 166,000 |
| Campaign duration | 50 h | two_day takes 44 h plus margin |
| Account rolling-24 h headroom | 20M | as in P3.0 |
| Campaign token budget (worst case, per rolling 24 h) | 115M | leaves 15M below the guard |

## 6. Stopping conditions

See `EXPERIMENT_PROTOCOL.md` §6. Before every unit, the ledger checks the unit's worst case against every cap and against the account's rolling-24 h usage from CloudWatch. A unit that wouldn't fit isn't started.

## 7. Timeline

| Step | Waits for | Approximate time |
|---|---|---|
| Setup and day 1 calibration | approval and other traffic quiet | 2.5 h |
| Day 2 calibration | ≥ 24 h after day 1 | 2 h |
| Freeze | day 2 | minutes, no AWS calls |
| Campaign | ≥ 24 h after day 2 | 24 h (one_day) or 44 h (two_day) |
| Analysis, report, data check, teardown | campaign end | about 2 h |

Elapsed time from approval to report is about 3.5 days with one_day, or 4.5 days with two_day.
