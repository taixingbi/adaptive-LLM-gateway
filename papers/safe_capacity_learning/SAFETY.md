# Safety — controller safety and AWS cost guardrails

## Controller safety (enforced in code, tested)

The learning policy chooses only a multiplier for the global budget Ĉ. It
cannot reach per-request admission.

| Rule | Where | Test |
|---|---|---|
| Tenant TPM, concurrency, slack and priority checks run unchanged for every arm | `gateway/app/admission/slo_aware.py`, delegated by `bandit_slo.py` | `test_capacity_cannot_bypass_tenant_quota_or_concurrency`, `test_bandit_policy_matches_slo_aware_decisions`, simulator `test_no_tenant_quota_bypass`, `test_no_concurrency_bypass` |
| Ĉ always in [Cmin, Cmax] = [50k, 2M]; non-finite values clamp to Cmin | `CapacityBounds.clamp` | `test_every_action_stays_within_bounds`, `test_random_walk_never_leaves_bounds`, `test_bounds_clamp_rejects_non_finite` |
| No step larger than the action set (×0.60 to ×1.30) | discrete action set + shield | `test_capacity_bounds_and_step_sizes` |
| Forwarded 429 rate > 1% or 5xx rate > 5% forces contraction (≤ ×0.7) | `SafetyShield.apply` | `test_shield_overrides_increase_on_provider_pressure`, `test_shield_5xx_contracts` |
| Any 429 or 5xx blocks an increase | `SafetyShield.apply` | `test_shield_blocks_increase_under_small_pressure` |
| Invalid or failed policy output: hold (or ×0.7 under pressure) | `SafetyShield.apply`, `try/except` in the controller | `test_invalid_action_fails_safe_to_hold`, `test_invalid_action_under_pressure_decreases`, `test_policy_exception_fails_safe` |
| Every override is logged with its reason | `ControlDecision.shield_reason`, gateway WARNING log, `controller.jsonl` | `test_learned_capacity_logs_every_decision_and_shield`, `test_shield_overrides_are_logged` |
| One decider per window across gateway tasks | Redis `SET NX` claim | `test_learned_capacity_one_decider_per_window` |
| Corrupt bandit state never crashes admission (fresh model instead) | `LearnedCapacity._load` | — |
| Reset puts Ĉ at C0 before each repetition and is verified | `/v1/admin/reset-adaptive` plus runner check | `test_bandit_reset_returns_c0_and_fresh_model`, `test_learned_capacity_warm_reset_restarts_at_c0` |

`safety_violations` is computed for every run: a decision outside the bounds,
or an increase applied while the 429 or 5xx threshold is exceeded. It must
be 0. On real Bedrock, any non-zero value stops the campaign.

## AWS cost and quota guardrails

Nothing calls AWS unless `--execute` is given. `python -m slc dry-run`,
`aws-plan` and `aws-preflight` without `--execute` only print commands.

Before any real run, `execute_plan` checks, in order:

1. `configs/aws.yaml` targets **us-east-2** and **`us.amazon.nova-micro-v1:0`**
   (the US cross-region profile; `amazon.nova-micro-v1:0` is rejected).
2. A preflight record exists, is no older than 6 h, and has status `ok`, for
   the same region and model.
3. The token estimate for each run is ≤ 60M, and for the whole invocation
   ≤ 400M.
4. The run directory has no results yet (no silent overwrite; use a new
   `--campaign`).
5. After deploy, gateway `/health` reports `bedrock_region=us-east-2` and the
   expected model, and the reset returns Ĉ = C0.

### Daily quota

- The preflight makes **one** smoke `converse` call. On
  `ThrottlingException: Too many tokens per day` it:
  - writes `experiments/runs/aws/preflight.json` with
    `status: quota_blocked`
  - raises `QuotaBlocked`
  - makes no further calls and **does not retry**
- In the gateway, a daily-quota error counts as a provider 429 (so the
  controllers contract) and is flagged `daily_quota_exhausted` on the request
  event.
- The run summariser checks for that flag. If any request has it, the run is
  marked `QUOTA_BLOCKED` and the campaign stops.
- Per the bedrock-runtime README, this error usually means the account's
  daily quota is **0**, not that a budget ran out. Waiting does not fix it.
  Restoring the default (5.76B tokens/day, quota code `L-D2912E70`) needs a
  support case.

### Provider throttling is not an admission failure

A Bedrock 429 is recorded as `bedrock_429` on an *admitted* request. A
gateway REJECT or queue timeout is `decision=REJECT`. The two are reported
separately (`provider_429_rate*` vs `reject_rate`).

### Spend you can't see in the token estimate

- The dev stack's ElastiCache Serverless, NAT and ALB cost money while they
  exist, even with `desired_count = 0`.
- Background load (`provider_contraction`, `mixed_shock`,
  `stochastic_nonstationary`) calls Bedrock directly with long prompts. Its
  estimate uses the simulator's `sim_tpm` as an order-of-magnitude stand-in.
- Pushing changes under `gateway/**` or `terraform/**` to `main` triggers
  `.github/workflows/dev.yml`, which deploys to the dev account. Push only
  when a deploy is intended.
