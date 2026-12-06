# P3.0 budget (pre-approval estimate)

Computed by `python -m p3.budget` from `configs/p3_0_24h.yaml`. Prices are from the AWS Price List API, read on 2026-12-06 (USE1-NovaMicro):
- input $0.035 per million tokens;
- output $0.14 per million tokens;
- prompt-cache read $0.00875 per million (not used).

**Worst case** means every response generates max_tokens = 1,000 output tokens. **Expected** assumes about 380 output tokens; calibration measures the real figure.

| Item | Requests | Tokens (expected) | Tokens (worst) | Cost (expected) | Cost (worst) |
|---|---|---|---|---|---|
| Calibration (32 at 0.2 RPS + 144 at 0.8 RPS) | 176 | 0.24M | 0.35M | $0.02 | $0.03 |
| Campaign: 48 windows × (60 + 240) | 14,400 | 19.9M | 28.8M | $1.27 | $2.52 |
| EC2 c7g.medium + public IPv4 + 20 GB gp3, ≤ 27 h | — | — | — | $1.17 | $1.17 |
| CloudWatch GetMetricData (≈ 1,160 metrics) | — | — | — | $0.01 | $0.01 |
| **Total** | **14,576** | **20.1M** | **29.2M** | **≈ $2.47** | **≈ $3.74** |

| Proposed cap | Limit | Worst-case use | Margin |
|---|---|---|---|
| Total AWS cost (including infrastructure) | $10 | $3.74 | 63% |
| Tokens per UTC day | 30M | 29.2M if the whole campaign fell in one UTC day; it spans two, so ≤ about 20M on either day | ≥ 3% (worst case, one day) |
| Requests | 50,000 | 14,576 | 71% |
| Duration | 24 h | 24 h of windows + calibration; dead-man stop at 27 h | — |

**The binding cap is tokens per day.** It limits the fixed-load rate to 0.83 RPS, worst case (`max_fixed_rps`). The runner checks each window's worst case against the measured ledger before sending anything, so no cap can be crossed.

**Account quotas** (applied, verified 2026-12-06):
- 8M TPM;
- 4,000 RPM;
- 5.76B tokens/day per model;
- **150M tokens/day across all models.**

Peak P3 load is 0.8 RPS: 48 RPM (1.2% of RPM) and about 65k tokens/min (0.8% of TPM). The cross-model daily quota is shared with every workload in the account. The preflight and every window check rolling 24 h account usage + worst case ≤ 130M.

**Not included:** data transfer out (raw data is about 50–100 MB copied to the Mac, about $0.01), and EBS snapshots (none).
