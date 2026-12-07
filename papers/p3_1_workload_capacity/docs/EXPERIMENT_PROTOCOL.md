# P3.1 experiment protocol

Status: prepared, not run.

## 1. Environment

| Item | Value |
|---|---|
| Account | personal research account 751605536513, us-east-1. No corporate or root credentials |
| Identity on the client | EC2 instance role `slc-capacity-ec2-client`, the same reviewed least-privilege policy as P3.0 (`../safe_capacity_learning/docs/research_iam_policy.json`). Re-creating it is an IAM change and needs owner approval. No keys on the host; IMDSv2 required |
| Client host | c7g.xlarge (4 vCPU Graviton3), Amazon Linux 2023, Python 3.11, boto3 1.36.16 (as validated). Chrony clock. Dead-man stops the instance after 52 h |
| API | ConverseStream to `us.amazon.nova-micro-v1:0`; temperature 0; top_p 1; SDK retries 0; connect timeout 10 s, read timeout 180 s; no prompt-cache blocks |
| Client code | `slc.reservation.client.invoke_stream`, `p3.window.Dispatcher` and the host instrumentation, all reused unmodified |

## 2. Dispatch

Each step or session is one *unit* with deterministic row offsets from its start S.
- The rows are split round-robin over **4 dispatch processes**, each with its own boto3 client and thread pool. One process can't sustain about 50 RPS of streaming because of Python's single-core limit.
- **Bounded concurrency:** 128 in flight per process. A request that would exceed this is recorded as `cap_skipped` and never sent; any skip fails the client gate.
- **Warm-up:** each process makes 2 zero-token calls at S − 30 s (maxTokens 10,001 → ValidationException, not billed).
- **Arrivals:** a 10 s linear ramp (N(t) = r t²/2R), then steady spacing 1/r. Open loop, no retries.
- **Per-process 1 s samples:** CPU, RSS, file descriptors, TCP connections, new and dropped connections, network bytes.
- **Per request:** request id, the x-amz headers, TTFT, e2e, TPOT, Bedrock `latencyMs`, input, output and cache tokens, stop reason, error code and message, throttle cause, dispatch lag and in-flight count.

## 3. Timelines

**A0, per workload:** 48 requests at 0.5 RPS (96 s), then a drain.

**Sweep step** (every 180 s):
- warm-up at S − 30 s;
- ramp [S, S + 10 s);
- steady [S + 10 s, S + 10 s + 45 s), or 60 s for midpoint and confirmation steps;
- drain ≤ 120 s, then idle.

**Campaign slot** (20 min = 1,200 s; offsets from slot start S, fixed whatever M is):

| Order | Probe (0.5 RPS × 120 s) | Measurement (10 s ramp + M) | Last activity incl. drain | Idle before next slot |
|---|---|---|---|---|
| probe first | 30–150 s | starts at 210 s | ≤ 640 s | ≥ 560 s |
| probe last | starts at 520 s | 30 s to 40 s + M | ≤ 760 s | ≥ 440 s |

- The CloudWatch fetch for the session runs at S + 900 s.
- Blocks: `one_day` = 6 contiguous 4 h blocks; `two_day` = blocks starting every 8 h.
- The first slot is the next UTC hh:00 at least 15 minutes after launch.
- A slot whose start is missed by more than 5 s is recorded as `missed`, never shifted.
- A restart never repeats a recorded session.

## 4. Isolation from other Bedrock traffic

P3.0 limitation 3. Isolation is organisational; the client measures and records it.

1. **Before each stage** the owner confirms that no other project or session will use Bedrock in the account. This is a blocker. RAGFailBench's instance role caused the P3.0 deviation.
2. Every reachable Claude session is messaged with the time window, and is told when it ends.
3. **Preflight** fails if any other model was active in the last 3 h.
4. **Before every step and session** the runner measures account-minus-profile invocations and tokens over the last 15 minutes from CloudWatch, recorded as `other_traffic_before`. The **monitor alerts** on any non-zero value.
5. **After every session** it records other traffic in [S − 60 s, S + 900 s) (`isolation.jsonl`). This feeds the pre-registered sensitivity analysis.
6. P3.1 does **not** change other projects' IAM, quotas or instances.

## 5. Monitoring and checkpointing

P3.0 limitation 6.

- **Heartbeat.** The runner rewrites `heartbeat.json` every 15 s with its PID, time, stage and current unit, and marks `exited` or `crashed` on exit.
- **Monitor.** `scripts/monitor.sh` runs on the Mac and is safe to restart at any time, including after a reboot. Every 60 s it:
  - checks the heartbeat age (alert above 120 s);
  - checks the PID with `kill -0`, which can't match its own command line;
  - checks for new step or session records, emitting one line each with status, attainment, 429s and other traffic.

  Every 20 minutes it copies the run folder with rsync, append-only.
- **EC2-side safeguards.** The EBS data survive Mac outages, and the dead-man stops the instance (EBS kept).
- **After a Mac or Claude restart.** The monitor is restarted first. A restart notice alone doesn't trigger action, so the first thing checked is the run status.

## 6. Stopping conditions

| Condition | Action |
|---|---|
| Approval withdrawn (re-read before every step and session) | stop before the next unit |
| Worst case of the next unit breaks a cap or the account's rolling-24 h headroom | that unit is `blocked`; stop |
| Daily quota exhausted, or AccessDenied, UnrecognizedClient or ExpiredToken | hard stop |
| > 20% 429 or 503 in the last 30 s of a phase | phase abort (no more dispatch in that phase) |
| 3 consecutive aborted sessions | campaign stops |
| A 429 during the sweep | escalation stops (never above that rate) |
| Client gate fails during the sweep | the step is `client_invalid`; no provider conclusion above it |
| Cost ≥ $45, own tokens ≥ 120M per UTC day, ≥ 400,000 requests, campaign > 50 h | stop (ledger guard, worst case first) |

## 7. Data products (per run, `experiments/runs/p3_1/`; git-ignored, manifest committed)

| Stage | Files |
|---|---|
| Preflight | `preflight-*.json` |
| A0 | `a0.jsonl`, `a0_adjustments.jsonl`, `workloads_frozen.json`, `a0/` |
| Sweep | `steps.jsonl`, `capacity.json`, `sweep/W*/stepNN.{requests,samples}.jsonl`, `.meta.json`, `.w*.spec.json` |
| Freeze and campaign | `frozen_design.json`, `campaign.json`, `sessions.jsonl`, `sessions/sNN.*`, `cloudwatch/sNN.json`, `isolation.jsonl` |
| Run state | `ledger.json`, `heartbeat.json` |

After each stage, the data is copied to the Mac and its SHA-256 compared on both sides. Then `experiments/evidence/p3_1_manifest.json` is committed and the run folder is made read-only. EC2 is torn down only after that check.

## 8. Analysis and figures

Both commands use only real data. Synthetic outputs go to `plots/synthetic/` and are titled SYNTHETIC.

```
python -m p31.analysis      # experiments/summaries/p3_1_analysis.json
python -m p31.figures       # experiments/plots/p3_1_fig01..10
```

## 9. Exact commands (after approval)

```bash
# 0. owner sets approval in configs/p3_1.yaml: approved, approved_by, approved_utc, scope:
#    [workload_calibration, sweep, campaign], and campaign.fallback_if_infeasible
cd papers/p3_1_workload_capacity
P31_APPROVED_IAM=1 P31_APPROVED_BUDGET=1 bash scripts/ec2_setup.sh      # role, instance, deps, 22 tests, preflight
scripts/monitor.sh 60 1200 &                                            # on the Mac (or via the Monitor tool)

# Day 1
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && python3.11 -m p31.runner preflight'
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && tmux new -d -s a0 "python3.11 -u -m p31.runner a0 2>&1 | tee -a experiments/runs/p3_1/a0.log"'
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && tmux new -d -s sw "python3.11 -u -m p31.runner sweep --workloads W1,W2 2>&1 | tee -a experiments/runs/p3_1/sweep.log"'
#   then stop the instance (EBS kept) until day 2

# Day 2 (>= 24 h after day 1; the runner refuses earlier if the headroom is short)
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && tmux new -d -s sw "python3.11 -u -m p31.runner sweep --workloads W3,W4 2>&1 | tee -a experiments/runs/p3_1/sweep.log"'
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && python3.11 -m p31.runner freeze'      # branch C1/C2/C3 or stop
#   stop the instance until the campaign (>= 24 h after day 2)

# Campaign
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && python3.11 -m p31.runner preflight && tmux new -d -s p31 "python3.11 -u -m p31.runner campaign 2>&1 | tee -a experiments/runs/p3_1/campaign.log"'
```
