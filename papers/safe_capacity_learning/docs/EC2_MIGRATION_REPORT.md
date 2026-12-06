# EC2 migration report (Phase A)

2026-12-05 to 2026-12-06. All times are UTC, with New York time in brackets where useful. Data: `experiments/runs/capacity/capacity-phase-2/{S,C}`, checkpointed to the Mac.

## 1. What was set up

| Resource | Value | Notes |
|---|---|---|
| Instance | `i-006ef460f11caa561`, c7g.xlarge (4 vCPU Graviton3, 7.6 GiB), us-east-1a, default VPC | Launched 23:41 UTC (18:41 EST). AL2023 arm64 `ami-0b8bfede19f8da7aa`, 20 GB gp3, IMDSv2 required |
| Software | Python 3.11.14, boto3 1.36.16 (pinned, same as the Mac), numpy, pyyaml | Code copied by rsync from the registered commit `8ad19e8`; no gateway |
| Identity | Instance role `slc-capacity-ec2-client`, inline policy `slc-capacity-least-privilege` = `docs/research_iam_policy.json` | Allows Nova Micro through the US profile only (invoke and stream), read-only STS, Service Quotas and CloudWatch, and regions us-east-1/2 and us-west-2 only. No access keys exist on the host. Preflight confirms the ARN `assumed-role/slc-capacity-ec2-client/i-006ef460f11caa561` |
| Network | Security group `sg-0e73686ceeebe96e3`: SSH from the owner's IP only; outbound HTTPS to Bedrock over the public endpoint | Key pair `slc-capacity-ec2` (ed25519); the private key is only in `~/.ssh` on the Mac |
| Runtime cap | `shutdown -h +680` at boot, with shutdown behaviour = terminate | The instance terminates itself by 11:02 UTC on 2026-12-06 (11.4 h) even without a controller |
| Clock | chrony against Amazon Time Sync (169.254.169.123) | Offset about 1 µs at preflight |
| Tags | `Project=slc-capacity-phase2` on the instance, volume, key pair and security group | Used for teardown |

The IAM role and instance profile are new resources created for the approved migration. No existing IAM user, role or account setting was changed.

## 2. Validation (smoke window + calibration ladder, 3,428 requests)

| Check | Result |
|---|---|
| Bedrock connectivity | 3,428 of 3,428 requests succeeded. No transport, 429 or 503 errors |
| Request ID and headers | 3,428 of 3,428 events carry `aws_request_id` and `x-amzn-requestid` |
| Connection pooling and reuse | New HTTPS connections per window = peak concurrency, not request count: 22 new connections for 1,397 requests at 16 RPS, with at most 24 established TCP:443 sockets. Connections are reused across requests. 2 "dropped connection" resets per window, at client start-up |
| TCP/TLS behaviour | No connect or TLS failures. At 16 RPS fewer than 25 sockets were in use (the Mac's phase-1 bursts opened about 1,500 simultaneously) |
| CPU and memory | Mean client CPU 1.2% of 4 vCPU at 16 RPS (peak 0.18 cores). RSS ≤ 78 MB |
| File descriptors | ≤ 28 open (limit 65,535) |
| Dispatch accuracy | Lateness p50 0.09 ms, p99 ≤ 0.53 ms, max 0.9 ms at every level (gate: p99 ≤ 50 ms). Achieved rate = offered rate (every scheduled request dispatched) |
| Transport reliability | 0 transport errors in 3,428 requests (95% upper bound 0.09% by the rule of three) |

**Conclusion.** The EC2 client is reliable at the planned load with large margins: CPU, sockets and dispatch timing are all at least 40× inside the gates.

**What this does not show.** It does not show where the phase-1 connection failures came from. The two set-ups differ in host, network path and load (simultaneous 1,521-request bursts against ≤ 16 RPS open loop). The Mac, the home router or NAT, connection management and the network path all remain possible causes.

## 3. Cost so far (EC2)

c7g.xlarge costs $0.1445/h, plus about $0.0022/h for 20 GB of gp3 and $0.005/h for a public IPv4: about $0.152/h. The 11.4 h cap therefore gives a worst case of about **$1.73**, against the $5 cap. Final runtime and cost are recorded at teardown in `REVISED_RESEARCH_RESULTS.md`.
