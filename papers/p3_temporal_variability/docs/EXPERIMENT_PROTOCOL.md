# P3.0 experiment protocol: 24-hour pilot

Frozen configuration: `configs/p3_0_24h.yaml`. The values marked CANDIDATE are frozen by calibration (§6).

## 1. Fixed configuration

| Item | Value | How it is held constant |
|---|---|---|
| Provider, account | Amazon Bedrock, personal research account 751605536513 | Preflight checks the account ID |
| Model, profile, tier | Nova Micro, `us.amazon.nova-micro-v1:0`, On-Demand | Config hash |
| Source region | us-east-1 | Preflight. The execution region is **not observable**: CloudTrail `ConverseStream` events carry no inference region, so it is recorded as unknown, never assumed |
| Client host | One EC2 c7g.medium in us-east-1a for the whole campaign | Instance ID recorded. The dead-man timer *stops* the instance, so its EBS data survive |
| Client code | `p3.window` + `slc.reservation.client.invoke_stream`: ConverseStream, SDK retries off, request ID and `x-amz*` headers recorded | Code commit recorded |
| Credentials | Instance role `slc-capacity-ec2-client`, least privilege (`../safe_capacity_learning/docs/research_iam_policy.json`); no keys on the host | **Blocker B1**: the role was deleted at the end of capacity phase 2 and re-creating it is an IAM change |
| Prompts | 16 operations-notes prompts, about 1,000 input tokens, asking for 24 numbered points (about 380 output tokens); identical order in every window | Config hash. Calibration measures real token counts |
| Generation | max_tokens 1,000; temperature 0; topP 1; streaming; no `cachePoint` (cache tokens still recorded) | Config hash |
| Load | Baseline 0.2 RPS steady for 300 s (60 requests); fixed 0.8 RPS steady for 300 s (240 requests); identical schedule in every window | Config hash |
| Connections | Fresh client process each window. Warm-up at S − 30 s: 2 zero-token calls (maxTokens 10,001 → `ValidationException`, not billed) | Same code path every window |
| Timeouts, retries | Connect 10 s, read 120 s, no retries; bounded concurrency of 32 in flight (requests blocked by it are recorded as `cap_skipped`, not sent) | Config hash |

**Other traffic.** On 2026-12-02 to 12-04 the account carried other Bedrock workloads: gpt-oss-120b, qwen3-32b and deepseek-v3.2, about 40–60M tokens/day. There has been none since 12-04, and no other Nova Micro traffic. They share the 150M cross-model daily quota.
- Before the campaign: owner confirmation that those projects stay paused (**blocker B3**).
- During the campaign: account-wide CloudWatch usage is recorded every window.
- Preflight requires no other Bedrock model to have been active in the previous 3 h.
- A concurrent Claude session preparing a capacity "phase 3" in `safe_capacity_learning` must not send Bedrock traffic during the campaign (**B3**).

## 2. Window timeline

Windows start at UTC hh:00:00 and hh:30:00 (S). There are 48 windows, and the first is the first half-hour at least 10 minutes after launch.

| Offset | Action |
|---|---|
| S − 50 s | Runner re-reads the approval; budget check against the window's worst case (every output = max_tokens); account 24 h usage from CloudWatch |
| S − 30 s | Window process: 2 zero-token warm-up calls |
| S … S + 300 s | Baseline probe: 60 requests, 0.2 RPS steady |
| S + 300 … S + 600 s | Fixed-load benchmark: 240 requests, 0.8 RPS steady |
| ≤ S + 720 s | Drain in-flight requests (≤ 120 s). Write requests, samples and meta; append to `windows.jsonl`; update the ledger |
| S + 900 s | CloudWatch fetch for [S − 2 min, S + 15 min], 1-minute data, profile and account dimensions. Metrics: Invocations, InvocationThrottles, InvocationServerErrors, InvocationClientErrors, Input/OutputTokenCount, EstimatedTPMQuotaUsage, InvocationLatency, TimeToFirstToken, OutputTokensPerSecond (unavailable metrics are recorded as empty) |
| until S + 1800 s | Cooldown: no traffic |

**Missed windows.** If the runner reaches a window more than 5 s after its start (crash, reboot, network loss), that window is recorded as `missed` and the next scheduled window runs at its own time. The schedule never shifts.

**Restart.** A restart reads `windows.jsonl` and never repeats a recorded window.

## 3. Recorded data

**Per request:**
- UTC and America/New_York start time;
- scheduled time, actual dispatch time and dispatch lag;
- TTFT, TPOT and e2e;
- input, output, cache-read and cache-write tokens, and the declared max_tokens;
- requests outstanding at dispatch;
- HTTP status, exception type and the raw provider message;
- AWS request ID and `x-amz*` headers;
- connection failures and timeouts;
- stop reason.

**Every 1 s, from the client:** CPU, RSS, open file descriptors, established TCP:443 connections, network rx/tx bytes per second, load average, and new and reset HTTPS connections.

**Per window:** the summary in `windows.jsonl` (all §7 aggregates of the plan, per phase), and the CloudWatch rows.

## 4. Safety gates

| Gate | Rule | Action |
|---|---|---|
| Approval | `approval.approved`, `approved_by`, `approved_utc`; command in scope. Re-read before every window | Refuse or stop |
| Per-window worst case | Ledger plus this window's worst case must fit: 50,000 requests total, 30M tokens per UTC day, $10 total (Bedrock + CloudWatch + EC2 accrued) | Window recorded as `blocked`; campaign stops |
| Account quota headroom | CloudWatch rolling 24 h account tokens + window worst case ≤ 150M − 20M | Same |
| Daily quota exhausted / credentials | Any "too many tokens per day", AccessDenied, UnrecognizedClient or ExpiredToken | Campaign stops; **never retried** |
| Phase overload | > 20% 429/503 among requests finished in the last 30 s (≥ 10) | Phase stops dispatching; window marked `aborted`; 3 aborted windows in a row stop the campaign |
| Bursts | Steady arrivals only: 0.2 then 0.8 RPS, ≤ 32 in flight | By design |

## 5. Load level, and why it is not near an SLO boundary

The plan asks for a fixed rate near the previously observed SLO boundary. Two facts make that impossible within this pilot:
1. **No boundary was observed.** Capacity phase 2 saw no load-dependent latency and no errors up to 16 RPS (short prompts).
2. **The token cap fixes the rate.** With 1,000 input tokens and max_tokens 1,000, the worst case is 2,000 tokens per request. The 30M-token daily cap then allows at most **0.83 RPS** in the fixed phase (`p3.budget.max_fixed_rps`). Even 16 RPS for 5 minutes in each of 48 windows would need about 313M tokens/day, twice the account's 150M cross-model daily quota.

P3.0 therefore uses **0.8 RPS**, four times the baseline rate. It measures temporal variation in performance at a light, constant load and makes no claim about SLO-boundary capacity. Measuring capacity at predetermined times is P3.2 (bounded load sweeps), which needs its own budget.

## 6. Calibration (before freezing; billable, 176 requests)

`python -m p3.runner calibrate` runs one window-shaped probe:
- 32 requests at 0.2 RPS, every prompt twice;
- then 144 requests at 0.8 RPS.

It then applies the freeze rule of `PREREGISTRATION.md` §6 and writes `calibration.json`, including the measured input and output token distribution and the config hash. Note that **max_tokens is a cap, not the generated length.**

## 7. Data handling

- Raw data stays on the instance's EBS volume until it is copied to the Mac by `rsync` (at least every 6 h while the campaign runs, and at the end) and checked by SHA-256.
- After the final copy, the instance and its temporary resources are deleted, unless the owner keeps them for P3.1.
- Local commits only; nothing is pushed.

## 8. Exact commands (after approval)

```bash
# Mac, papers/p3_temporal_variability
python -m pytest -q                                   # 23 tests
python -m p3.budget                                   # worst-case budget
P3_APPROVED_IAM=1 P3_APPROVED_BUDGET=1 bash scripts/ec2_setup.sh   # role, key, SG, instance, deps, tests, preflight

# EC2, ~/papers/p3_temporal_variability (after setting approval in configs/p3_0_24h.yaml and syncing it)
python3.11 -m p3.runner preflight
python3.11 -m p3.runner calibrate                     # freezes or reports what to change
tmux new -d -s p3 'python3.11 -u -m p3.runner campaign 2>&1 | tee -a experiments/runs/p3_0_24h/campaign.log'
python3.11 -m p3.runner status

# Mac, after the campaign
rsync -az ec2-user@IP:papers/p3_temporal_variability/experiments/runs/ experiments/runs/
python -m p3.analysis && python -m p3.figures
```
