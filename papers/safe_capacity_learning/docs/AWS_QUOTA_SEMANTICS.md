# AWS Bedrock quota semantics, as documented (checked 2026-12-04)

This file separates what AWS documents from what this project assumes.
Anything not quoted from AWS below is an assumption until E0 or E1 measures
it.

## Sources read

| Source | Status |
|---|---|
| docs.aws.amazon.com/bedrock/latest/userguide/quotas-token-burndown.html | read in full |
| docs.aws.amazon.com/bedrock/latest/userguide/monitoring-cw.html | read in full |
| docs.aws.amazon.com/bedrock/latest/userguide/quotas.html, quotas-runtime | read |
| docs.aws.amazon.com/nova/latest/userguide/what-is-nova.html | read (Nova Micro limits) |
| repost.aws/articles/ARfUsSkaWeSLiWZbv0OVSG1Q (TPM/RPM quota monitoring dashboard) | **HTTP 403 to automated fetch: not read.** Anything it says still needs checking by a person. |
| aws.amazon.com/bedrock/pricing | fetched, but the Nova Micro price rows did not render; **prices unverified** |

## Documented by AWS

**Token reservation and consumption** (quotas-token-burndown):

1. At request start, AWS deducts this sum from the quotas: "Total input
   tokens + max_tokens". "The request is throttled if you exceed a quota."
2. During processing: "The quota consumed by the request is periodically
   adjusted to account for the actual number of output tokens generated."
3. At the end: consumption = `InputTokenCount + CacheWriteInputTokenCount
   + (OutputTokenCount x burndown rate)`, and "any unused tokens are
   replenished to your quota".
4. "CacheReadInputTokenCount don't contribute to this calculation and are
   not counted toward your quota."
5. Burndown rates above 1 are listed only for Anthropic and some OpenAI
   models. "Unless otherwise specified in the model card, the burndown rate
   for all other models is 1:1." Nova Micro is not listed, so its rate is
   **1 by default**. This is an inference: the Nova Micro model card itself
   was not checked.
6. Billing is not multiplied by burndown. AWS's worked example: 1,500 tokens
   depleted from the quota, but "billed for 1,100 tokens".
7. Burndown applies to the bedrock-runtime endpoint (Converse,
   ConverseStream, InvokeModel*).

**Quota types** (quotas-runtime): TPM is the "maximum number of tokens per
minute (input + output, combined)". There are separate cross-region and
on-demand TPM quotas per model, an RPM quota "enforced for some models …
and not others", and a cross-model tokens-per-day quota. The values that
apply come from Service Quotas, and AWS notes they "might be lower than the
default values".

**Nova Micro** (Nova user guide): context window 128k, maximum output 10K
tokens, inference profile `us.amazon.nova-micro-v1:0`.

**CloudWatch, namespace `AWS/Bedrock`** (monitoring-cw):

| Metric | Unit | Note quoted from AWS |
|---|---|---|
| Invocations | Count | accepted requests; "includes requests that later failed"; excludes throttled |
| InvocationThrottles | Count | "Throttled requests aren't counted in the Invocations, InvocationClientErrors, or InvocationServerErrors metrics" |
| InvocationClientErrors, InvocationServerErrors | Count | |
| InputTokenCount, OutputTokenCount | Count | |
| CacheReadInputTokenCount | Count | "don't count toward your TPM quota" |
| CacheWriteInputTokenCount | Count | "count toward your TPM quota" |
| EstimatedTPMQuotaUsage | Count | "an approximation and does not reflect the reservation-based token consumption that drives throttling decisions … Do not use this metric as the sole indicator for quota use" |
| TimeToFirstToken | ms | streaming APIs only |
| InvocationLatency | ms | |

Dimensions: metrics are published "both with and without the ModelId
dimension".

## Not documented (treated as unknown)

| Question | Why it matters | How we find out |
|---|---|---|
| Is TPM enforced as a fixed one-minute window, a sliding window, or a refilling bucket? | Decides how much the reservation term matters (next section). | E1, designed to tell the models apart |
| How quickly, and how often, is the in-flight deduction "periodically adjusted"? | Sets how long unused reservation stays held | E1 latency vs throttling, and E1-L |
| Which `ModelId` value carries cross-region profile traffic: `us.amazon.nova-micro-v1:0` or `amazon.nova-micro-v1:0`? | The CloudWatch collector must read the right series | E0 `list-metrics`; the collector queries both, plus account-wide |
| CloudWatch period and reporting delay | O2 controllers may only use data that has already arrived | the collector records `fetched_at` for every datapoint; delay = first fetch − end of period |
| Whether RPM is enforced for Nova Micro CRIS | It may cap E1 load before TPM | E0 Service Quotas; E1 throttle pattern |
| Current applied TPM, RPM and tokens-per-day values in us-east-2 | Feasibility, and whether E1 is inconclusive by design | E0 |
| Nova Micro price in us-east-2 (cross-region) | Cost guardrails | E0 `aws pricing get-products` |

The historical paper values (8M TPM and 400 RPM, account in us-east-1) are
**not** assumed to hold. The bedrock-runtime README lists these us-east-2
defaults: CRIS TPM 8M (`L-DC7FF66C`), CRIS RPM 4,000 (`L-3F110E0F`), and
tokens per day 5.76B (`L-D2912E70`). Applied values can be lower, including
0.

## Measured in E0 (2026-12-04, account 751605536513)

See `E0_READINESS_REPORT.md`. In short:
- Cross-region profile traffic is reported under
  `ModelId=us.amazon.nova-micro-v1:0` (and account-wide), not under the base
  model ID.
- `EstimatedTPMQuotaUsage` equalled input + output for three tiny calls,
  not input + maxTokens.
- The applied Nova Micro quotas changed from 8M/400/207M to 0/0/0 during
  account verification, while calls still succeeded. Unresolved.

## Two bracketing models of the reservation effect

| Model | What counts against TPM | What it predicts at E1-D (500 in, max 4096, ~100 out) |
|---|---|---|
| **window** | every reservation made in the minute; unused tokens are not returned within that minute | throttling once RPM × 4,596 > TPM, i.e. ≈ 1,741 RPM at 8M, while actual use is still about 13% of quota |
| **in-flight** | the reservation only while the request is in flight; the unused part returns at completion | extra pressure ≈ arrival rate × latency × (reservation − consumption): only a few % of 8M at E1 rates; matters only near saturation |

AWS's wording ("replenished", "periodically adjusted") fits the in-flight
model better. That would also make the reservation effect small except near
the quota. E1 tests this instead of assuming it.

## Terms used in this project

- **Nominal initial reservation** = input tokens + max_tokens (measured
  input tokens when available).
- **Estimated final consumption** = input + cache writes + output ×
  burndown (1 for Nova Micro, by AWS's default rule).
- **Hidden reservation pressure / shared-quota contention**: quota held by
  *other* clients' outstanding reservations. It is never described as a
  change to Bedrock's physical capacity.
- CloudWatch values are per-period aggregates. They are **never** treated as
  instantaneous reservation balances.
