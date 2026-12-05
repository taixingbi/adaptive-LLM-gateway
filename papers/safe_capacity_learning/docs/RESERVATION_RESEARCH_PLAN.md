# Research plan — hidden token reservation pressure

Follow-on to `../EXPERIMENT_PLAN.md`, where the safe contextual bandit lost
to the rule-based controller on every simulated workload. That result
stands. The simulator is **not** retuned to make learning win, and PPO is
not trained.

## Hypothesis under test (not assumed)

Bedrock deducts `input + max_tokens` when a request starts and returns the
unused part when it completes (AWS, quotas-token-burndown). So **other
clients' outstanding reservations may make the forwarding headroom
available to a gateway partially observable and time-varying.** This can
happen even with a fixed TPM quota and observable aggregate consumption.

Valid outcomes include each of these, and each will be reported as found:

- reservation pressure materially changes throttling;
- CloudWatch aggregates are insufficient for short-term headroom;
- more observability removes most of the need for learning;
- simple predictive heuristics beat learning;
- learning helps only under predictable regimes;
- learning gives no advantage;
- **inconclusive**, because the account's quota cannot be approached
  within budget.

## Stages and gates

| Stage | Content | Gate to continue |
|---|---|---|
| **A** (done) | Read AWS docs; protocol; E1 implementation; unit tests; synthetic dry run; cost and quota estimates | — |
| **B** (this report) | Exact E0 and smoke commands; deployment readiness | **Your explicit approval** before any AWS call |
| **C** | E0, then the E1 smoke, then the formal E1 | E1 must be VALID and not INCONCLUSIVE before E2 is considered |
| **D** | E2 hidden reservation pressure (`reservation_e2_background_DRAFT.yaml`), then E3 observability ablation, E4 controller comparison and E5 predictability | E2 must show a foreground effect at matched actual consumption before E3–E5 |

No stage is skipped. The gateway is not deployed and nothing is pushed
without an explicit request.

## E1 in one paragraph

E1 sends identical prompts on identical arrival schedules with max_tokens of
128, 512, 1024 or 4096. Actual output is held at about 100 tokens. It
measures throttling, TTFT and actual consumption. It is built to separate
two models of quota enforcement:

- **window**: reservations count for the minute.
- **in-flight**: only outstanding reservations count.

Full protocol: `RESERVATION_EXPERIMENT_PROTOCOL.md`. Quota facts:
`AWS_QUOTA_SEMANTICS.md`.

## E2 in one paragraph

Application A is the existing gateway (fixed foreground workload, 100
tenants, SLO-aware admission). Application B is the independent client in
`slc/reservation/client.py`. It bypasses the gateway and shares the quota
pool, under groups B0–B5: none, low or high max_tokens at a fixed rate,
changing max_tokens, changing rate, or both.

The question is whether foreground 429s or TTFT change with B's
**reservations** while B's **actual consumption** is matched (B1 vs B2). The
controller never sees B's schedule or labels. Injected load is called
*hidden reservation pressure* or *shared-quota contention*. It is never
described as a change in Bedrock's physical capacity.

## E3–E5

See `OBSERVABILITY_ABLATION.md`: settings O1/O2/O3, controllers C0–C6 plus
a shield-only baseline, RQ1–RQ3, background patterns W1–W7, and separate
training, development and held-out seeds.

## Safety

- The SafetyShield stays independent of learning.
- Tenant TPM/RPM, concurrency, SLO admission and capacity bounds are
  unchanged.
- New per-experiment limits (requests, reserved tokens, estimated cost,
  duration), an emergency stop file, daily-quota stop, and zero SDK
  retries.

All of these are declared in `experiments/configs/reservation_e1.yaml`
before any formal run. Neither the shield nor the guardrails guarantee zero
429s or zero SLO violations.

## Data integrity

| Data | Location | Treatment |
|---|---|---|
| Original paper results | `analysis/result_paper/`, `analysis/archive/` | untouched |
| Earlier study outputs | `experiments/runs/{sim,aws}/` | untouched |
| New E1/E2 data | `experiments/runs/reservation/<mode>/<campaign>/` | existing run directories are never overwritten |
| Synthetic dry-run output | — | labelled `synthetic` in every file and plot title; never used as a result |

## Deviations

| Date | Change | Reason |
|---|---|---|
| — | — | — |
