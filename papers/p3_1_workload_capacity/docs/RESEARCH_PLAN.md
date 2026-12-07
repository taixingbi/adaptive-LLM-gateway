# P3.1 research plan: workload-aware temporal capacity variability

Status: prepared 2026-12-07, **not run**. Nothing billable has been sent for P3.1.

## 1. Why P3.1

P3.0 found that Nova Micro's time to first token (TTFT) varied over one day by about 12–14% in median and about 30% in p95. The commit and tag are `7a01f97` and `results/p3-0-20261207`; the report is `../p3_temporal_variability/docs/P3_0_REPORT.md`.

Two things stopped P3.0 from going further:
- **Load.** It measured at 0.2 and 0.8 RPS, far below any capacity limit, so it says nothing about whether variability changes near capacity.
- **Workload.** It used a single shape: about 1,000 tokens in and 400 out.

P3.1 asks whether temporal variability is amplified near the SLO capacity boundary, and whether different workload shapes are differently sensitive to time.

## 2. Research questions

| RQ | Question | Primary quantity |
|---|---|---|
| RQ1 | Does temporal variability increase as offered load approaches the sustainable capacity? | τ, the temporal SD of session median TTFT; heavy minus light, per workload and pooled |
| RQ2 | Do input-heavy and output-heavy workloads differ in temporal sensitivity? | Contrasts of τ: W2 vs W3, long vs short input, long vs short output. Sensitivity β to the common temporal factor |
| RQ3 | Can identical near-capacity workloads get different throttling, SLO attainment and goodput at different times? | Per condition across sessions: the range, plus a homogeneity test on per-request indicators |
| RQ4 | Does temporal variability raise false regression detection at higher loads? | A/A false-flag rate by load level (negative controls). Flag rate with an injected slowdown (synthetic positive controls) |
| RQ5 | Do randomized execution order and contemporaneous baselines reduce benchmark errors? | Order-effect estimates, raw against probe-adjusted τ, and detector false-flag rate together with miss rate |

## 3. Unchanged from P3.0

Everything below is the same as in P3.0. No other model or region is added.
- Amazon Bedrock, Nova Micro, inference profile `us.amazon.nova-micro-v1:0`.
- Source region us-east-1, On-Demand tier.
- ConverseStream, temperature 0, SDK retries disabled.
- EC2 client with the same least-privilege instance role.

## 4. Design in brief

| Stage | What | Detail |
|---|---|---|
| A0 | Workload calibration | For each workload, 48 requests at 0.5 RPS. It measures the actual input and output token counts and freezes the prompt parameters (`CAPACITY_CALIBRATION_PLAN.md` §2) |
| A | Capacity sweep | Open loop, one workload at a time. A ladder of rates (10 s linear ramp + 45 s steady) up to a quota-safe ceiling, then a midpoint and 2 confirmations near the boundary. Gives C_ref(W), labelled as a *boundary* (performance or quota 429) or as a *lower bound* (§3) |
| B | Load levels | Light 20%, medium 60% and heavy 90% of C_ref(W). Absolute RPS values are frozen before the campaign |
| C | Campaign | 4 workloads × 3 levels = 12 conditions; 6 blocks of 4 h with 12 sessions of 20 min each; 72 sessions with 6 repetitions per condition. Each session has a workload-matched reference probe (0.5 RPS, 60 requests) placed first or last by design. The order is counterbalanced (Williams square). Rates are fixed during the campaign |

Workloads, with SLOs fixed before any data:

| | Input tokens | Target output | max_tokens (cap) | SLO: TTFT / TPOT / e2e |
|---|---|---|---|---|
| W1 | 500 | 128 | 256 | 1.0 s / 10 ms / 3.0 s |
| W2 | 4,000 | 128 | 256 | 1.5 s / 10 ms / 3.5 s |
| W3 | 500 | 1,000 | 1,500 | 1.0 s / 10 ms / 12.0 s |
| W4 | 4,000 | 1,000 | 1,500 | 1.5 s / 10 ms / 12.5 s |

## 5. The binding constraint: the cross-model daily token quota

The applied quotas were verified read-only on 2026-12-07:

| Quota | Value | Adjustable? |
|---|---|---|
| Cross-model tokens per day | **150M** | not adjustable |
| Tokens per minute (TPM) | 8M | adjustable, but this study does not raise it |
| Requests per minute (RPM) | 4,000 | not adjustable |

At the quota-safe ceiling (80% of RPM and of TPM), a heavy session of W2, W3 or W4 uses about 5–6M tokens per minute. The daily quota therefore allows only about 20 minutes of near-quota load per rolling 24 h. Consequences, all computed by `p31.budget` and `p31.design`:

1. **Calibration takes two days.** Worst case is 183M tokens in total: W1 + W2 need 76M, then W3 + W4 need 108M, at least 24 h later. Each sweep runs whole, never split across days.
2. **The 24 h campaign may be infeasible.** It depends on the capacity found.
   - **If every workload is quota-limited:** the 72 sessions need 124M tokens expected and 142M worst case even at a 30 s measurement, over the 115M campaign budget.
   - **If capacity is lower** (a performance boundary below the ceiling): the 24 h design fits. At 50% of the ceiling, M = 50 s.
3. **The fallback is pre-registered, and the owner chooses it before any data.**
   - **two_day (recommended):** the same 72 sessions in six 4 h blocks starting every 8 h over 48 h, so the same three times of day are measured on two days. This fits at M = 50 s with the load still relative to C_ref.
   - **fixed_load:** 24 h at 0.425 × C_ref, labelled as fixed load, not capacity.
   - **stop.**

## 6. P3.0 limitations and how P3.1 addresses them

| # | P3.0 limitation | P3.1 response |
|---|---|---|
| 1 | Only low loads, so no capacity variability could be seen | Capacity sweep (A), then three relative load levels up to 90% of C_ref |
| 2 | The low-load probe always ran before the fixed load (order and warm-up bias) | Probe position randomized and balanced: 3 first and 3 last per condition, 6 of each per block. Order effect estimated (RQ5). Condition order counterbalanced, no fixed neighbours. 10 s ramps, identical zero-token warm-up |
| 3 | About 71,700 calls from other projects during P3.0 | (a) Owner confirmation that no other project runs, a blocker. (b) Message to every reachable session. (c) Preflight check on other models in the last 3 h. (d) CloudWatch account-minus-profile check before every step and session, plus an in-session measurement afterwards. (e) Pre-registered sensitivity analysis without affected sessions. P3.1 cannot block other identities: that would be an IAM change to other projects' resources, which needs the owner's own action |
| 4 | Baseline correction reversed the day/night difference | Raw and probe-adjusted results are pre-registered as co-primary with neither preferred, and the probe is workload-matched. The probe-adjusted τ is a measured quantity (RQ5), not a correction assumed to work |
| 5 | One 24 h run cannot show daily periodicity | P3.1 still claims no periodicity. The two_day fallback repeats each time of day once, which is descriptive only. Periodicity is left to a later multi-day study |
| 6 | Defective watcher (`pgrep` matched its own SSH command; loops lived in a temp folder lost in a reboot) | The runner writes `heartbeat.json` every 15 s. `scripts/monitor.sh` checks the heartbeat's age and its PID with `kill -0`; that check is tested. It lives in the repo, is restartable, logs to `experiments/monitor/`, and alerts on a stale heartbeat, a dead PID, failed checkpoints and other traffic |

## 7. Out of scope

- Seven-day or multi-model campaigns.
- RL or bandit training.
- Any change to the adaptive gateway controller.
- Quota increases.
- Any claim about AWS internal scheduling, routing or other customers' load.

## 8. Deliverables

| Kind | Items |
|---|---|
| Documents | `RESEARCH_PLAN.md`, `PREREGISTRATION.md`, `EXPERIMENT_PROTOCOL.md`, `CAPACITY_CALIBRATION_PLAN.md`, `BUDGET.md`, `RELATED_WORK.md` |
| Config | `configs/p3_1.yaml` |
| Code | `p31/`: workload, sweep, design, budget, session, runner, analysis, synth, figures |
| Tests | `tests/test_p31.py` (23 tests) |
| Scripts | `scripts/ec2_setup.sh`, `scripts/monitor.sh` |
| Synthetic figures | `experiments/plots/synthetic/` (git-ignored) |
