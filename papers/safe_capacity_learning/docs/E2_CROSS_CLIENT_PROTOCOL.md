# E2: Hidden cross-client interference, pilot protocol

Status: prepared, NOT run. It needs the campaign approval in `experiments/configs/capacity_campaign.yaml` (scope `E2P`).
Config: `experiments/configs/capacity_e2_pilot.yaml`. Code: `slc/capacity/runner.py` (`run_e2p`), `slc/capacity/e2clients.py`, `slc/capacity/analysis.py` (`e2_analyze`).

## 1. Question

When one client sends large-max_tokens requests, do other, independent clients of the same managed inference service see more capacity errors, or slower responses?

- The previous campaign skipped E2 because no gateway was deployed in the research account.
- This pilot needs no gateway: it uses two standalone, instrumented Bedrock clients.

## 2. What "independent" means here, and what it does not

| Property | Application A (foreground) | Application B (background) |
|---|---|---|
| OS process | its own (`python -m slc.capacity.e2clients foreground`) | separate (8 dispatcher worker processes) |
| boto3 session, client, connection pool | its own | its own (one per worker) |
| What it knows | only its own fixed schedule (start, end, rate), passed on the command line | its own burst |
| Output file | `foreground.jsonl` | `background.jsonl` (experiment-side reference only) |
| Account / region / model / quota pool | same | same |

Limits of the design:
- **Same account.** A and B share the account's quotas, so this is cross-*client* interference within one account, not cross-*tenant* interference between AWS customers.
- **Cross-tenant is out of scope.** Testing it would need a second AWS account, which needs explicit new authorization. It must never be used to get around quotas.
- **Shared credentials.** A and B use the same IAM identity (`research-admin`). Separate identities would not change the quota pool and are not needed.

## 3. Pilot design

- **Background conditions (B):**
  - B0: no background traffic
  - B1: 1,521 requests at max_tokens 128
  - B2: the same burst at max_tokens 4,096
  - B3: the same burst at max_tokens 10,000

  These are the E1-R bursts, fired at hh:mm:01 with the same dispatcher and warm-ups.
- **Foreground (A):** open loop at 5 requests/s (300 RPM), max_tokens 128, the same prompt and decoding, running from fire − 30 s to fire + 60 s (450 requests per window). No retries and no feedback from errors or latency.
- **Structure:** 3 blocks × 4 conditions = 12 windows. Condition order is randomized within each block (seed 20261207), with ≥ 90 s cooldown between windows.
- **Segments of A's requests, by start time:**
  - *baseline*: fire − 30 s to fire
  - *exposed*: fire to fire + 30 s
  - *after*: fire + 30 s to fire + 60 s
- **RPM:** the busiest minute holds B's 1,521 warm-ups and 1,521 requests plus A's 300, i.e. 3,342 (84% of the RPM quota).

**Pilot budget:** 32,778 requests, 9.3M tokens, $0.53, about 36 minutes.

## 4. Endpoints

- **Primary (for the later confirmatory E2):** A's provider capacity-503 share in the exposed segment (`classify == capacity_503`).
- **Secondary:**
  - for A: 429 share; TTFT p50/p95 and end-to-end p50/p95 (exposed minus baseline); success share; SLO goodput (TTFT ≤ 2 s and end-to-end ≤ 5 s)
  - for B, as reference only: 503 share
  - aggregate CloudWatch consumption per minute

## 5. What the pilot is for

The pilot is not confirmatory. It answers:

1. **Isolation.** A's events must never contain B's fields. A's dispatch lateness (`dispatch_lateness_s`) should have p99 below 50 ms, so A's offered schedule does not depend on B.
2. **No quota artefacts.** Throttles (429) should be 0 for A and B; any 429 invalidates that window.
3. **Feasibility.** A's request volume is enough to see a change. The pilot gives the between-window variance of A's exposed-minus-baseline TTFT and A's 503 counts, which size the confirmatory E2.
4. **First reading** (descriptive only):

| Observation | Reading allowed |
|---|---|
| B3 gets 503s, A gets none in any condition | Consistent with a request-level effect only (at the pilot's power: 3 B3 windows × 150 exposed A requests; rule-of-three bound ≈ 0.7% on A's 503 rate) |
| A gets 503s or a TTFT increase in B2/B3 and not in B0/B1 | Candidate cross-client interference; requires the confirmatory E2 |
| Neither A nor B gets 503s | E2 effect not observable under current conditions; check E1-R first |

Cross-client interference is never claimed without foreground evidence from the confirmatory E2.

**Window-2 hint (exploratory, same client):** 0 of 300 max_tokens-128 probes got a 503 while conditioners in the same trial did, in one trial 5.5% of them. This suggests a request-level effect, but the probes shared processes with the conditioners, so it says nothing about other clients.

## 6. Confirmatory E2 (sized after the pilot; pre-registered separately)

- **Design:** B0 vs B3 (B1 and B2 optional), randomized blocks.
- **Unit:** the window.
- **Primary test:** paired sign-flip test of A's exposed capacity-503 share, B3 − B0.
- **Co-primary, if A has no 503s:** A's exposed-minus-baseline TTFT p50.
- **Sample size:** from the pilot variance and the E1-R episode rate. Expected 20–40 blocks, about 25–50M tokens.

## 7. Gateway integration (prepared, not deployed)

If E2 shows foreground effects, the next step is to put the existing multi-tenant gateway in front of A, and optionally B, as separate tenants, then repeat E2 with gateway-side admission.

- This needs a gateway deployment in the research account.
- It is not done automatically: it needs explicit approval, and the infrastructure cost must be added to the budget.

## 8. Commands (after approval only)

```bash
python -m slc.capacity.runner status                  # shows the approval problems; must be empty for E2P
python -m slc.capacity.runner preflight --session 1   # STS, quotas, 24 h usage (no inference)
python -m slc.capacity.runner e2p                     # 12 windows; resumable; stops on gate/safety rules
python -m slc.capacity.analysis e2p experiments/runs/capacity/capacity-phase-1/E2P
```
