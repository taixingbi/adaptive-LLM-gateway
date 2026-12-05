# Revised experiment protocol: realistic gateway workloads (capacity phase 2)

Written 2026-12-05 18:50 EST (23:50 UTC), before any phase-2 data. Config: `experiments/configs/capacity_phase2.yaml`. Code: `slc/capacity/realistic.py` (runner, open-loop client) and `slc/capacity/realistic_analysis.py` (analysis). Hypotheses, endpoints and decision rules are in `REVISED_PREREGISTRATION.md`.

## 1. Why the direction changed

| Earlier work | Status now |
|---|---|
| Window 2 (E1-L), 2026-12-05: bursts of 1,000–1,700 simultaneous requests, up to ~2× nominal TPM reservation | Kept as is. Classified as **extreme stress characterization** |
| Capacity phase 1 (E1-R), 2026-12-05 22:00–22:42 UTC: 7 of 30 blocks of 1,521-request bursts from the Mac | **Discontinued, not resumed.** 4 of the 7 blocks were invalid: up to 91% of a trial's requests failed with client `EndpointConnectionError`. The cause was on the client side, but its exact location is **not established**: the Mac, the home router or NAT, connection management, or the network path. Data preserved read-only, with a manifest. Also classified as extreme stress characterization |

None of these results are pooled with phase 2: the client host, network path, arrival process and load level all differ. The exploratory window-2 503 finding stays exploratory. Phase 2 does not try to reproduce it by raising concurrency.

## 2. Objective

Characterize Bedrock (Nova Micro through the `us.amazon.nova-micro-v1:0` profile, source region us-east-1) under the load an LLM gateway would actually send it:
- open-loop arrivals at a few to 16 requests per second;
- realistic workload shapes;
- three max_tokens settings;
- two independent clients.

Then decide whether there is a meaningful and predictable admission-control problem before any learning.

16 RPS is a **provisional operating reference**, not a provider capacity limit. Per-minute and per-day token quotas are configured limits. They are not the instantaneous serving capacity, and nothing here treats them as such.

## 3. Client platform (Phase A)

| Item | Value |
|---|---|
| Host | EC2 c7g.xlarge (4 vCPU Graviton3, 8 GB), us-east-1a, default VPC, AL2023 arm64, Python 3.11, boto3 1.36.16 (same as the Mac) |
| Identity | Instance role `slc-capacity-ec2-client`. Its inline policy is `docs/research_iam_policy.json`: invoke Nova Micro through the US cross-region profile only, plus read-only STS, Service Quotas and CloudWatch. Regions are limited to us-east-1, us-east-2 and us-west-2. No long-lived keys on the host. IMDSv2 required |
| Access | SSH key `slc-capacity-ec2`; the security group admits port 22 from the owner's IP only |
| Runtime cap | `shutdown -h +680` at boot, with instance-initiated shutdown set to terminate. The instance terminates itself before 12 h even if the controller loses contact |
| Data | Results are copied to the Mac after every completed stage (checkpoint). The instance is terminated only after the data is preserved |

Validation (`EC2_MIGRATION_REPORT.md`) comes from the smoke window and the calibration ladder:
- connectivity;
- connection reuse: new HTTPS connections counted from urllib3, plus established TCP:443 sockets;
- TLS and transport errors;
- CPU, RSS and file descriptors;
- dispatch lateness;
- request IDs and `x-amz*` headers on every response.

## 4. Client design

- **One open-loop client per OS process**, each with its own boto3 client and connection pool (up to 512). Request k is sent at t0 + t_k whatever happened before. There is no feedback from errors or latency.
- **SDK retries are off.** Every provider response is one recorded event.
- **Recorded per request:**
  - the scheduled time and the dispatch lateness;
  - in-flight count at start;
  - TTFT and end-to-end latency;
  - input and output tokens, and stop reason;
  - HTTP status, error code and message;
  - AWS request ID and response headers;
  - nominal reservation (input + max_tokens) and the estimated consumption.
- **Sampled every 0.5 s per client:**
  - in-flight count;
  - established TCP:443 sockets;
  - CPU cores used;
  - RSS;
  - open file descriptors;
  - cumulative new and reset HTTPS connections;
  - load average.
- **Prompts:**
  - *Short* is the phase-1 family: 16 rotating topics, 384 input tokens, about 101 output tokens, temperature 0.
  - *Long* is the same family padded to about 1,750 input tokens, with a 40-point answer of about 500 output tokens.
- **Windows start on a whole minute** divisible by the stage cycle (120 s, or 180 s in D), so the CloudWatch 1-minute metrics line up. The cooldown is the rest of the cycle.
- **Stopping within a window:** a client stops dispatching on a hard stop (daily quota exhausted, or AccessDenied, UnrecognizedClient or ExpiredToken), or on overload: more than 5% 429/503 among requests that finished in the last 30 s, with at least 20 requests. A stop also stops the stage.

## 5. Stages

| Stage | Design | Windows | Requests (est.) | Tokens (est.) |
|---|---|---|---|---|
| Smoke | 0.5 RPS steady, 60 s, max_tokens 1,024 | 1 | 30 | 0.01M |
| **C** calibration | Poisson at 1, 2, 4, 8, 12, 16 RPS. 60 s windows up to 8 RPS, then 90 s. max_tokens 1,024. Advance only if the gate passes (§6) | 6 | 3.4k | 1.7M |
| **D** workload shapes | Mean = 0.5 × operating level (8 RPS if 16 passes). 120 s windows, W1–W6 × 2 reps in seeded random order. max_tokens 1,024 | 12 | 11.4k | 7.1M |
| **E** reservation sensitivity | Poisson at the operating level, 90 s per trial. Arms R1 = 128, R2 = 4,096, R3 = 10,000. 8 blocks; arm order random within each block. **The same arrival times and prompt sequence for all three arms of a block** | 24 | 34.4k | 16.8M |
| **F** cross-client | A: Poisson 4 RPS, short prompts, max_tokens 128, its own process. B: its own process, under B0–B3. 90 s windows × 8 reps. Rep 1 runs in increasing-demand order; reps 2–8 are randomized. A's schedule is identical across conditions within a rep | 32 | 27.4k | 13.4M |
| **G** observability | CloudWatch 1-minute poller every 15 s during E and F. Offline analysis of delay, nominal vs actual tokens, and temporal correlation | — | 0 | 0 |

**W1–W6** (mean rate matched at 0.5 × operating):
- W1 steady.
- W2 Poisson.
- W3 bounded bursts: every 15 s, B requests land within 0.5 s, and the Poisson base is lowered to keep the mean. **B is derived from calibration** as ceil(operating RPS × e2e p95 at the operating level), the requests the reference rate keeps in flight. It is capped at 75% of one period's mean arrivals.
- W4 Poisson, with 20% long requests at random.
- W5 sinusoidal rate, mean ±75%, 60 s period.
- W6 steady rate; every request in the first 3 s of each 15 s is long (20% long, clustered in time). W4 and W6 have the same token mix and differ only in its timing.

**F background conditions:**
- B0: none.
- B1: Poisson 4 RPS, max_tokens 1,024.
- B2: Poisson 12 RPS, max_tokens 10,000.
- B3: piecewise Poisson, 15 s segments at 0/4/8/12/8/4 RPS, max_tokens alternating 1,024 and 10,000 (mean 6 RPS).

With A at 4 RPS, aggregate demand peaks at 16 RPS = the operating reference. If calibration stops below 16 RPS, every B rate is scaled so A + B ≤ the operating level.

At its peak, 16 RPS is 960 RPM (24% of the 4,000 RPM quota) and about 0.47M actual tokens per minute (6% of 8M TPM). Nominal outstanding reservation at R3 is about 16 RPS × ~1.5 s × 10.4k ≈ 0.25M tokens.

## 6. Gates

| Gate | Rule | Used for |
|---|---|---|
| Client (outcome-blind) | All scheduled requests dispatched. Transport errors ≤ 0.5% (calibration) or ≤ 1% (E/F validity). Dispatch lateness p99 ≤ 50 ms (calibration) or ≤ 100 ms (E/F). Achieved rate within 3% of offered. Client CPU < 70% | Every calibration level. E/F window validity |
| Provider (calibration only) | 429 share ≤ 1%, any-503 share ≤ 1% | Advancing to the next calibration level. A failure ends the ladder: the operating level is the highest passing level |
| Quota and budget | Stage preflight: account, role, region, applied quotas unchanged. Rolling 24 h account tokens + the stage estimate ≤ 150M − 30M margin. Stage within the 60M per-UTC-day cap and the campaign ceilings. Ledger check before every window | Every stage and window |
| Approval | `approval.approved`, `approved_by`, `approved_utc` set, and the stage in scope. Re-read before every window | Every window |

The order is A → smoke → C → D → E → F. Each stage starts only after the previous one completed and its data were checkpointed to the Mac. Stage D and later use the operating level from `C/calibration.json`.

## 7. Budget

Phase 1 consumption counts against the retained ceilings.

| | Requests | Tokens | Bedrock + CloudWatch |
|---|---|---|---|
| Phase 1 (carried over) | 68,082 | 14.69M | $0.84 |
| Phase 2 estimate (smoke + C–F) | ~76.6k | ~38.9M | ~$2.2 (measured prices) |
| **Total** | **~145k** | **~53.6M** | **~$3.1** |
| Ceiling | 360,000 | 95M (≤ 60M per UTC day) | $8 |

EC2 cost is about $0.145/h (c7g.xlarge) plus 20 GB gp3 and one public IPv4. 12 h comes to about $1.85, against the $5 cap.

The cross-model daily quota of 150M tokens is treated conservatively as a rolling 24 h window. At 23:45 UTC on 2026-12-05 the account had used about 75M in 24 h (window 2, phase 1 and any other use). So the per-stage preflight may hold F until older usage leaves the window. If so, that is recorded and F runs later. The margin is never lowered.

## 8. Commands (on the EC2 host, in `~/slc/papers/safe_capacity_learning`)

```
python3.11 -m slc.capacity.realistic preflight --stage C && python3.11 -m slc.capacity.realistic smoke
python3.11 -m slc.capacity.realistic calib
python3.11 -m slc.capacity.realistic preflight --stage D && python3.11 -m slc.capacity.realistic shapes
python3.11 -m slc.capacity.realistic preflight --stage E && python3.11 -m slc.capacity.realistic tokens
python3.11 -m slc.capacity.realistic preflight --stage F && python3.11 -m slc.capacity.realistic xclient
python3.11 -m slc.capacity.realistic status
python3.11 -m slc.capacity.realistic_analysis          # offline, also on the Mac after rsync
```

## 9. Not done in this phase

No gateway deployment. No PPO, no sequential RL, no bandit tuning. No artificial concurrency to reproduce the window-2 503s. No claims about AWS-internal resource allocation: nominal reservation is a client-side quantity.
