# P3.0 report: 24-hour temporal-variability pilot

**Status: not yet run.** No P3 request has been sent. This file will hold the results after the campaign. Nothing below is a measurement.

## Preparation completed (2026-12-06, America/New_York)

| Step | Result |
|---|---|
| Earlier evidence preserved | Window-2, capacity phase-1 and phase-2 manifests re-verified: no file missing, added or changed. Capacity campaigns are off (`approved: false`). Tag `checkpoint/pre-p3-20261206` |
| Study created | `papers/p3_temporal_variability/`, reusing the validated client in place |
| Related work | `RELATED_WORK.md`; checked and recalled entries are marked |
| Runner | `p3.window` (one window per process; bounded concurrency; zero-token warm-up) and `p3.runner` (gated, resumable, wall-clock schedule, missed windows recorded, worst-case budget guard before every window, CloudWatch per window) |
| Offline validation | 23 tests pass. On synthetic data the analysis recovers known structure: no temporal effect gives homogeneity p = 0.33 and ICC ≈ 0; a 25% day/night shift gives p = 0.0002 and ICC 0.30. A design flaw was found and fixed before registration: a rank test that treated the 60-request baseline as exact gave 37–52% false flags with no temporal effect. Synthetic figures are in `experiments/plots/synthetic/`, labelled SYNTHETIC |
| AWS readiness (read-only) | Identity ResearchAdmin (account 751605536513). Applied quotas 8M TPM, 4,000 RPM, 5.76B/day per model, 150M/day cross-model. Prices confirmed. No compute running. No other Bedrock traffic since 2026-12-04. CloudTrail has no inference region. Rolling 24 h account usage 113.7M at about 06:45 ET (mostly capacity phase 2, which ages out of the window by about 21:40 ET on 2026-12-06) |

## Remaining blockers before the 24 h campaign

| ID | Blocker | Needed from the owner |
|---|---|---|
| B1 | There is no EC2 research environment: it and its least-privilege role were deleted at the end of capacity phase 2. The P3 plan says "no IAM changes", but an EC2 client without long-lived keys needs that instance role re-created | Explicit approval to re-create `slc-capacity-ec2-client` with the same reviewed policy (`scripts/ec2_setup.sh`) |
| B2 | The fixed-load rate cannot be "near the SLO boundary": no boundary exists up to 16 RPS, and the 30M-token daily cap allows at most 0.83 RPS worst case | Accept 0.8 RPS (fixed load = 4× baseline), or raise the daily token cap |
| B3 | Account-level interference: (a) other Bedrock workloads ran on 12-02 to 12-04; (b) another Claude session is preparing capacity "phase 3" files in `safe_capacity_learning` right now | Confirm both stay idle for the 24 h |
| B4 | Budget approval | Set `approval.approved: true`, `approved_by`, `approved_utc` in `configs/p3_0_24h.yaml` |
| B5 | Start time. The preflight requires rolling-24 h account usage + 30M ≤ 130M, i.e. usage ≤ 100M. It was 113.7M at 06:56 ET, mostly window 2 (07:25–13:30 ET on 2026-12-05) plus capacity phases 1–2. Projected from CloudWatch's 5-min data: 98.1M at 08:56 ET and 52.9M from 13:30 ET. **Earliest start: about 09:00 ET on 2026-12-06.** The preflight decides; the margin is not lowered | Nothing: a timing constraint |
