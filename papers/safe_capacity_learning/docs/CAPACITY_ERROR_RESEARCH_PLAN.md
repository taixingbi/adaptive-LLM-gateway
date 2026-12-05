# Capacity-error research plan: hidden provider capacity pressure in managed LLM serving

Date: 2026-12-05 (New York time). Status: **P0 done; E1-R and the E2 pilot ready; NO billable inference has been made in this phase.** The next step is a decision by the account owner (§9).

Companion documents:
- `UPDATED_RESEARCH_QUESTIONS.md`: RQ1–RQ5 and what is already established
- `P0_EVIDENCE_AUDIT.md`: preservation and the audit of the 336 503s
- `E1R_PREREGISTRATION.md`: confirmatory replication, frozen
- `E1D_DOSE_RESPONSE_PROTOCOL.md`, `E1S_SUSTAINED_PRESSURE_PROTOCOL.md`, `E2_CROSS_CLIENT_PROTOCOL.md`

## 1. Stages and validation gates

| Stage | What | Gate to enter | Gate to leave | State |
|---|---|---|---|---|
| P0 | Preserve and audit window-2 evidence | — | Manifest verifies; audit reproduces 336 / 14:0 / CloudWatch match | **Done** |
| E1-R | 30 randomized blocks R1/R2/R3, 2 sessions | Approval (§9); preflight ok on the day; schedule hash matches the preregistration | 30 valid blocks, or a safety stop; analysis per the preregistration | Ready |
| E2 pilot | 12 windows, A foreground plus B background | Same approval; runs in session 1 after E1-R blocks 1–15 | Feasibility checks in `E2_CROSS_CLIENT_PROTOCOL.md` §5 | Ready |
| E1-D | Dose-response grid plus iso-reservation cells | E1-R analyzed; new approval | Model comparison and the six figures | Offline |
| E1-S | Sustained reservation flow | E1-R analyzed; new approval | Temporal summaries | Offline |
| E2 (confirmatory) | Sized from the pilot | Pilot passes its feasibility checks; separate preregistration; new approval | Pre-registered test | Not designed in detail |
| E3 | Predictability, O1/O2/O3 | E1-S or E2 traces exist | Chronological held-out evaluation | Code ready |
| E4 | Reservation-aware admission control | E1-R replicated, or E2 shows foreground effects | — | Plan only (§6) |

## 2. Verified environment (2026-12-05, about 15:05 EST; read-only calls)

| Item | Value | How |
|---|---|---|
| Identity | `arn:aws:sts::751605536513:assumed-role/ResearchAdmin/research-admin` | `sts get-caller-identity --profile research-admin` |
| Source region | us-east-1 | profile config |
| Model | `us.amazon.nova-micro-v1:0`; Bedrock chooses the destination region among us-east-1, us-east-2 and us-west-2 | — |
| TPM | 8,000,000 (L-DC7FF66C, applied, adjustable) | Service Quotas `get-service-quota` |
| RPM | 4,000 (L-3F110E0F, applied) | same |
| Model tokens per day | 5.76B (L-D2912E70) | same |
| Cross-model tokens per day | **150M** (L-E3F10727, applied; the AWS default is 700M) | same |
| Account token usage on 2026-12-05 (UTC day) | 60.79M (48.03M input, 12.76M output); 252,523 invocations | CloudWatch account-level Sum |
| Headroom left today under the cross-model quota | ≈ 89.2M tokens | 150M − 60.79M |

The cross-model daily quota is the binding daily constraint. AWS does not document whether it resets at 00:00 UTC or works as a rolling 24 h window, so the preflight conservatively uses the account's last-24-hour usage.

## 3. Budget for the proposed campaign (`python -m slc.capacity.budget`)

The window-1/2 authorization ($20, 75M tokens/day, 400k requests, 8 h) covered the completed campaign. Its unused remainder is **not** reused.

| Experiment | Requests (incl. zero-token warm-ups) | Tokens | Cost | Runtime | Peak requests/min |
|---|---|---|---|---|---|
| E1-R, 30 blocks | 291,780 | 70.8M | $4.02 | 3.75 h | 3,242 |
| E1-R, if all 3 replacement blocks are needed | +29,178 | +7.0M | +$0.40 | +0.4 h | — |
| E2 pilot | 32,778 | 9.3M | $0.53 | 0.6 h | 3,342 |
| CloudWatch reads (preflights, reconciliation) | — | — | < $0.05 | — | — |
| **Proposed total (worst case)** | **≈ 354k** | **≈ 87M** | **≈ $5.0** | **≈ 4.7 h** | < 4,000 |
| Offline only: E1-D / E1-S (not requested now) | 178,752 / 59,760 | 43.3M / 29.0M | $2.46 / $1.65 | 4.2 h / 1.6 h | — |

How the estimates are built:
- **Per-request tokens:** 384 input + 101 output, measured in window 2 for this prompt whatever max_tokens was. Errors are costed as if successful (upper bound).
- **Pricing:** Nova Micro in us-east-1, $0.035 per M input tokens and $0.14 per M output tokens. Reserved tokens are not billed; only actual tokens are.

**Proposed caps for approval** (`experiments/configs/capacity_campaign.yaml`):
- **Totals:** $8, 95M tokens, 360k requests
- **Per day:** ≤ 60M tokens per UTC day
- **Sessions:** 2 sessions ≥ 12 h apart, ≤ 4 h each

Planned session load (both under 60M/day, and under 150M even if other usage reached 60M):
- **Session 1:** E1-R blocks 1–15 (35.4M) + E2 pilot (9.3M) = 44.7M tokens
- **Session 2:** blocks 16–30 (35.4M) + up to 3 replacement blocks (7.0M) ≤ 42.4M tokens

## 4. Exact commands

```bash
cd papers/safe_capacity_learning
# offline, any time
python -m slc.capacity.evidence verify
python -m slc.capacity.audit
python -m slc.capacity.designs e1r | tail -1     # must print sha256 6cfeb63d...a8a2e
python -m slc.capacity.budget
python -m pytest tests -q                        # 183 study tests (plus gateway 106, loadgen 8)

# billable: only after the approval block in experiments/configs/capacity_campaign.yaml is filled in
python -m slc.capacity.runner status             # lists approval problems; must be empty
python -m slc.capacity.runner preflight --session 1
python -m slc.capacity.runner e1r --session 1    # blocks 1-15, ~1.9 h, resumable
python -m slc.capacity.runner e2p                # 12 windows, ~0.6 h
# >= 12 h later
python -m slc.capacity.runner preflight --session 2
python -m slc.capacity.runner e1r --session 2    # blocks 16-30 + replacements
python -m slc.capacity.analysis e1r experiments/runs/capacity/capacity-phase-1/E1R
python -m slc.capacity.analysis e2p experiments/runs/capacity/capacity-phase-1/E2P
python -m slc.capacity.cw_reconcile fetch        # optional: CloudWatch cross-check (edit W2_START/W2_END)
```

`runner` exits with `BLOCKED` (code 2) when any of these holds:
- approval is missing or the experiment is out of scope
- there is no passing preflight for the current UTC day
- a budget cap or the quota headroom would be exceeded
- a safety rule fires

It re-reads the approval before every trial, so setting `approved: false` stops a running campaign at the next trial.

## 5. Experiment summaries

- **E1-R (RQ1, RQ2):** 1,521-request bursts at max_tokens 128 / 4,096 / 10,000, otherwise identical; 30 randomized blocks.
  - **Primary:** R3 − R1 capacity-503 share, two-sided paired sign-flip test, α = 0.05.
  - **Power:** 0.96 at the window-2 episode rate, 0.36 if the rate halves.
  - **Instrumentation:** records request IDs, response headers and the worker process for every call.
  - **Validity:** one outcome-blind rule for every arm.
  - Details: `E1R_PREREGISTRATION.md`.
- **E2 pilot (RQ3):** independent foreground client A (5 requests/s, max_tokens 128) against background client B bursts (none, 128, 4,096, 10,000); 3 blocks. Measures feasibility and variance only; A must show effects before any interference claim.
- **E1-D (RQ2):** 5 max_tokens levels × 4 concurrency levels, plus 5 iso-reservation cells; cross-validated model comparison of max_tokens, concurrency, aggregate nominal reservation and interaction.
- **E1-S (RQ2b):** sustained outstanding reservation of 1.5–2× TPM is infeasible (≤ 0.33× TPM within the RPM quota at matched consumption). Studies sustained per-minute reservation *flow* (1.6–3.1× TPM) over 15–120 s, plus recovery.

## 6. E3 and E4 plans

**E3: observability and predictability (RQ4).** Code: `slc/capacity/predict.py`, tests in `tests/test_capacity.py`.
- **Information settings:**
  - **O1:** own offered, outstanding and nominal-outstanding requests, own TTFT from first tokens already seen, own 429/503s and completions already returned
  - **O2:** O1 + CloudWatch per-minute aggregates, each usable only from period end + 18.2 s (measured p90 delay)
  - **O3:** O2 + experiment-side background state, an upper-information reference and not AWS-internal state
- **Targets:** any capacity 503, and any SLO violation, in the next 5 s window.
- **Models:**
  - base rate
  - last value
  - EWMA
  - L2-regularized logistic regression
- **Evaluation:** chronological split by run (training runs strictly earlier than test runs); log loss, Brier score, AUC.
- **Leakage tests:**
  - events that end after τ, and CloudWatch periods not yet published at τ, cannot change features at τ
  - training runs precede test runs

**E4: reservation-aware admission control (RQ5).** Enter only if E1-R replicates or E2 shows foreground effects.
- **Controllers:**
  - C0 static-SLO admission
  - C1 the original rule-based adaptive controller
  - C2 C1 tuned
  - C3 a reservation-aware heuristic: admit while gateway-tracked nominal outstanding reservation stays below a budget
  - C4 a predictive controller using the best E3 model
  - C5 the existing safe contextual bandit
- **Fixed across controllers:** the same per-tenant policies and SLOs.
- **Two separate kinds of control:**
  - **(A) Admission:** whether and when a request is forwarded.
  - **(B) Output budget:** client-owned max_tokens. User-requested max_tokens is never lowered silently. Any output-budget policy is a separate, explicitly authorized arm, measured for truncation (`stop_reason == max_tokens`) and output quality.
- **Safety and scope:**
  - The SafetyShield stays independent of any learned component.
  - No PPO or sequential RL unless simpler controllers fail and delayed-action effects have been demonstrated.
  - Needs a gateway deployment, so infrastructure has to be approved separately.

## 7. AWS security and safety

- **Account and region:** personal research account only; us-east-1 only; no corporate resources; no root credentials (the runner uses the `research-admin` profile only).
- **Identity: a decision for the owner.** `research-admin` assumes `ResearchAdmin`, which has **AdministratorAccess**. The owner approved this earlier. The new instruction asks for "an authorized least-privilege identity" and also says not to change IAM automatically, so IAM has not been changed.
  - **Recommendation:** before E1-R, create a separate invoke-only role from the existing least-privilege draft `docs/research_iam_policy.json`. That draft allows Bedrock invoke on the Nova Micro inference profile and foundation model, read-only Service Quotas, CloudWatch and STS, and denies other regions.
  - Then set `identity:` in `capacity_campaign.yaml` to that profile. Set `expected_role:` to the new role name at the same time; the preflight checks it.
- **Root access keys:** the root access keys in the local `default` profile are still there and should be deleted, with MFA enabled on the root user. This session cannot verify that; its attempt to check was refused.
- **Overload prevention:**
  - bounded bursts of about 1 s
  - ≥ 90 s gaps between bursts
  - an independent RPM limiter in E1-S
  - pause and stop rules on the 503 and 429 shares
  - a stop on daily-quota messages
- **One identity only:** no multiple accounts or identities, and nothing that works around a quota.

## 8. Research integrity

- Window-2 results, raw data and the pre-declared verdict are preserved and unchanged: manifest `experiments/evidence/window2_raw_manifest.json`, tag `checkpoint/window2-evidence-20261205`.
- Exploratory findings (`P0_EVIDENCE_AUDIT.md`) are labeled as such and are not reused as confirmatory evidence.
- The E1-R hypotheses, endpoints, tests, thresholds, sample size and schedule are frozen. Deviations go in `E1R_PREREGISTRATION.md` §10.
- No internal AWS mechanism is claimed from any outcome.

## 9. Decision needed from the account owner

1. **Approve or amend the campaign caps** in `experiments/configs/capacity_campaign.yaml`, then set:
   - `approval.approved: true`
   - `approved_by`
   - `approved_utc`
   - `scope: [E1R, E2P]`
2. **Identity:** keep `research-admin` (AdministratorAccess), or create the least-privilege invoke role first (§7).
3. **Session times:** two sessions at least 12 h apart; session 1 runs E1-R blocks 1–15 plus the E2 pilot.
