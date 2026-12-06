# Updated research questions: hidden provider capacity pressure

Date: 2026-12-05. This replaces the reservation-throttling focus of `RESERVATION_RESEARCH_PLAN.md` for the next phase. Earlier documents and results stay as they are.

## What is already established (window 2, 2026-12-05; see `OVERNIGHT_RESEARCH_REPORT.md`)

| Finding | Status | Limitation |
|---|---|---|
| 0 of 3,400 probes throttled while nominal reservation was 1.08–1.97× the 8M TPM quota | Pre-declared E1-L: "H0 supported" | Covers bursts up to ~2× TPM only; a larger burst allowance is not ruled out |
| CloudWatch `EstimatedTPMQuotaUsage` tracks actual consumption, not outstanding reservations | Measured | One model, one account, one day |
| CloudWatch reporting delay: median 10.0 s, p90 18.2 s, never revised | Measured | Same as above |
| 336 HTTP 503 "Service capacity limit" errors, all on max_tokens 10,000 requests | **Exploratory** | Not pre-registered. Episodic (14 of 39 high trials). Clustered by connection pool. Possible time-of-day drift |
| The 503s are real provider-side rejections | Verified in P0: CloudWatch `InvocationServerErrors` matches minute by minute | Request IDs were not recorded for errors; fixed for the new campaign |
| Paired effect 0.48–0.57 pp depending on the denominator; 11–14 pairs favour low max_tokens and 0 the opposite | **Exploratory** | The size is uncertain to about a factor of three; relative risk cannot be estimated |
| Cross-client effects | **Not tested** | E2 skipped: no gateway in the account |

The study claims nothing about Bedrock's internal GPU scheduling, KV-cache or memory reservation, or capacity mechanisms. Everything here is observed at the API.

## Research questions

| RQ | Question | Experiment | Status |
|---|---|---|---|
| RQ1 | Under matched offered workloads, does increasing max_tokens causally increase the probability of provider capacity errors? | **E1-R**, pre-registered (`E1R_PREREGISTRATION.md`) | Ready; awaiting budget approval |
| RQ2 | Is there a dose-response relationship between max_tokens, concurrent nominal reservation and 503 probability? Which of max_tokens, concurrency or aggregate reservation explains it best? | E1-R trend test (R2), then **E1-D** grid with iso-reservation cells (`E1D_DOSE_RESPONSE_PROTOCOL.md`) | E1-D offline; gated on E1-R |
| RQ2b | Does sustained high reservation *flow* increase 503 frequency? Is there temporal structure? | **E1-S** (`E1S_SUSTAINED_PRESSURE_PROTOCOL.md`); sustained 1.5–2× *outstanding* reservation is infeasible under the RPM quota | Offline; gated |
| RQ3 | Do high-reservation requests interfere with other independent clients sharing the managed service? | **E2** pilot with two standalone clients (`E2_CROSS_CLIENT_PROTOCOL.md`), then a confirmatory E2 | Pilot ready; awaiting budget approval |
| RQ4 | Can gateway-observable signals predict impending provider capacity pressure? | **E3**, offline on E1-S/E2 traces: O1 gateway-only, O2 + CloudWatch (with delay), O3 + background reference | Code and leakage tests ready; needs traces |
| RQ5 | Can reservation-aware admission control improve goodput relative to the original rule-based controller? | **E4**, controllers C0–C5 | Only if E1-R or E2 gives sufficient evidence |

The aim is to characterize these effects, not to show that reinforcement learning is necessary.

## Outcomes accepted in advance

Each of these is a valid result and will be reported as found:

- The 503 effect replicates.
- The 503 effect does not replicate.
- max_tokens affects only the requesting client.
- Hidden reservations affect independent clients.
- CloudWatch is too delayed or too coarse for short-term prediction.
- Simple heuristics match or beat learned policies.
- Learning gives no meaningful improvement.

Hypotheses and thresholds are fixed before the confirmatory data exist and are not changed afterwards. Window-2 negative results (no throttling up to 2× TPM) stay in the record unchanged.

## Status update, 2026-12-05 21:40 EST: capacity phase 2

The 1,521-request burst E1-R was discontinued (see the `E1R_PREREGISTRATION.md` addendum). The questions were then tested at realistic gateway loads under `REVISED_PREREGISTRATION.md`. Results are in `REVISED_RESEARCH_RESULTS.md`.

| RQ | Phase-2 answer (≤ 16 RPS, Nova Micro, us-east-1) |
|---|---|
| RQ1 | max_tokens did not change provider errors (0 in every arm; pre-registered equivalence). TTFT was 37 ms **lower** at max_tokens 10,000 (pre-registered, significant) |
| RQ2 / RQ2b | No load dependence up to 16 RPS. No workload-shape effect. The E1-D grid and E1-S were not run (not part of the revised plan) |
| RQ3 | No cross-client interference (pre-registered equivalence) |
| RQ4 | Nothing to predict at these loads. Rare ~10 s stalls were not predictable from gateway signals; CloudWatch delay is ~6 s at 1-minute resolution |
| RQ5 | Not justified by the data. No learned controller was trained |
