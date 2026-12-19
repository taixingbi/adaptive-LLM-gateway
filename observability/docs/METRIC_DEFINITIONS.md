# Metric definitions

Sources, checked on 2026-12-19:

- [Bedrock runtime metrics](https://docs.aws.amazon.com/bedrock/latest/userguide/monitoring-runtime-metrics.html), "RM" below
- [How tokens are counted](https://docs.aws.amazon.com/bedrock/latest/userguide/quotas-token-burndown.html), "TB" below
- [AWS ML blog: TTFT and estimated quota consumption metrics](https://aws.amazon.com/blogs/machine-learning/improve-operational-visibility-for-inference-workloads-on-amazon-bedrock-with-new-cloudwatch-metrics-for-ttft-and-estimated-quota-consumption)

## CloudWatch inputs (namespace `AWS/Bedrock`, statistic `Sum`, 60-s period)

| Dashboard field | Metric | AWS definition (verbatim or condensed) |
|---|---|---|
| RPM | `Invocations` | Requests "that Amazon Bedrock accepted for processing … includes requests that later failed … doesn't include throttled requests" (RM) |
| Input tokens | `InputTokenCount` | Input tokens, "excluding cached tokens" (TB) |
| Cache-write tokens | `CacheWriteInputTokenCount` | "Number of input tokens written to the prompt cache. These tokens count toward your TPM quota" (RM) |
| Output tokens | `OutputTokenCount` | Output tokens (RM) |
| CloudWatch estimate | `EstimatedTPMQuotaUsage` | "an approximation and does not reflect the reservation-based token consumption that drives throttling decisions" (RM) |
| 429 throttles | `InvocationThrottles` | "Throttled requests aren't counted in the Invocations, InvocationClientErrors, or InvocationServerErrors metrics. The number of throttles you see will depend on your retry settings" (RM) |
| Server errors (5xx) | `InvocationServerErrors` | "AWS server-side errors", which are also counted in Invocations (RM). Not split by status code. |
| Client errors (4xx) | `InvocationClientErrors` | Client-side errors, which "includes requests that were rejected for exceeding a service quota; those requests are not counted as throttles" (RM) |

`CacheReadInputTokenCount` is not used: cache reads "are not counted toward your quota" (TB).

## Derived values

```
TPMQuotaUsage  = InputTokenCount + CacheWriteInputTokenCount + OutputTokenCount × BurndownRate      (TB, end of request)
TPMUtilization = TPMQuotaUsage / applied TPM quota
RPMUtilization = Invocations per minute / applied RPM quota
```

**Consumption, not reservation.** At the start of a request Bedrock deducts "Total input tokens + max_tokens"; at the
end it settles to the formula above and "any unused tokens are replenished" (TB). Throttling is decided on the
reservation, which CloudWatch does not publish. The dashboard shows consumption only, so utilization below 100% does
not guarantee that no requests will be throttled. It is quota utilization, not GPU, model-server or serving-capacity
utilization.

### Burndown rates

TB says: "The burndown rate for output tokens varies by Anthropic Claude model. Each Anthropic model card lists the
burndown rate", "GPT-5.6 Sol, GPT-5.6 Terra, and GPT-5.6 Luna … 10x", and "Unless otherwise specified in the model
card, the burndown rate for all other models is 1:1."

| Model family | Rate | Source |
|---|---|---|
| OpenAI GPT-5.6 Sol, Terra, Luna | 10 | TB |
| Claude 3.7 Sonnet, Sonnet 4, Opus 4 | 5 | TB (worked example for Sonnet 4), earlier TB revision |
| Claude Opus 4.1 | 5 | AWS docs and blog |
| Claude Sonnet/Opus 4.5 and 4.6, Haiku 4.5 | 5 | AWS ML blog |
| Claude 3, 3.5, Instant, v2 | 1 | earlier TB revision (1:1 for models other than those listed) |
| Any other Claude or GPT-5 model | **unknown** | The model card is not machine-readable here |
| All other models | 1 | TB default |

For an **unknown** rate, the dashboard does not guess:

- TPM usage comes from `EstimatedTPMQuotaUsage`.
- A minute without that datapoint is shown as unavailable.
- The rate implied by AWS's estimate is reported: (est − input − cache_write) / output.

On real Nova Micro data (Dec 6–19, 2026), the formula and `EstimatedTPMQuotaUsage` agree within 0.34% in total. 4.6% of
minutes differ by more than 2%, consistent with requests being counted in a neighboring minute.

## Dimensions: account-wide versus project-specific

- **Per model:** each model uses the series with only the `ModelId` dimension. On P3.1 data (2026-12-14 17:00–21:00Z)
  that series equals the `ProjectId=default` series and the no-dimension account total exactly (23,268,988 input
  tokens), so it is the account-wide per-model total.
- **Errors without a model:** "If a request fails before Amazon Bedrock determines which model the request targets,
  the metrics for that request are published without the `ModelId` dimension … filtering by `ModelId` can undercount
  errors" (RM). The summary cards therefore also show region-wide totals from the no-dimension series, labelled
  "all models".
- **Long context:** `ContextWindow` = 1M requests also publish under `ModelId` alone (RM), so they are included.

## Zero, missing, pending and incomplete data

| State | Rule | Shown as |
|---|---|---|
| `data` | At least one metric has a datapoint in the period | Values. A metric without a datapoint in that period is 0, except the CloudWatch estimate, which is shown as unavailable. |
| `zero` | No datapoint, the period ended more than 5 minutes ago, and the CloudWatch response was complete | 0. Bedrock publishes nothing for minutes without invocations. |
| `pending` | No datapoint, and the period ended less than 5 minutes ago | Grey band, no line |
| `incomplete` | No datapoint, and the response reported `PartialData`, `InternalError`, `Forbidden` or messages | Grey band, a warning banner, and a re-request on the next poll |
| `missing` | The bucket has no record at all | Grey band |

- **Cache-write tokens** are drawn only if `CacheWriteInputTokenCount` was published in the window. Otherwise the legend
  says "no datapoints published"; the formula still adds 0, as AWS specifies.
- **Error metrics** appear in CloudWatch only after the first such event. A minute with invocations but no error
  datapoint therefore counts 0 errors.

## Publication delay and late data

The dashboard refreshes every 10 s, but CloudWatch publishes 1-minute periods, typically within 1–2 minutes. AWS
documents no exact delay. The 5-minute settle window and the 15-minute re-read window absorb late datapoints; a
corrected value replaces the earlier one (deduplicated by model, region and timestamp). Periods older than 15 minutes
are treated as final.

## Retention and aggregation

- **Retention:** CloudWatch keeps 60-s data for 15 days and 300-s data for 63 days. Ranges reaching beyond 15 days use
  300-s periods for that part, so peaks there are 5-minute averages, which can understate the one-minute peak. The chart
  subtitle says so.
- **Buckets:** 15m and 1h use 1-minute buckets, 1d 5 minutes, 1w 30 minutes, 1m 1 hour.
  - TPM and RPM: the time-weighted average, maximum and minimum of the per-minute rates. A bucket is never the sum of
    its minute TPMs.
  - Tokens: the average per minute.
  - Errors: summed.
  - Utilization: average and peak.

## Quotas: current versus historical values

Applied quotas come from Service Quotas (`ListServiceQuotas`). The match is by exact name:
`<scope> model inference tokens|requests per minute for <Provider> <Model>[ V1]`, where scope comes from the id prefix
(`us.`/`eu.`/`apac.` → Cross-region, `global.` → Global cross-region, none → On-demand). Long-context,
latency-optimized and custom-deployment variants are excluded. An application inference profile, or a model whose
quota name differs, gets no match, and utilization is then n/a.

The reference line is the **current** applied value. Service Quotas keeps no history of applied values, only of
increase requests (`ListRequestedServiceQuotaChangeHistoryByQuota`). The quota card shows the date of the latest
approved request, or "no increase requests". On 2026-12-19, the Nova Micro TPM quota (L-DC7FF66C) had no increase
requests. A change AWS makes to a default value would not be visible, so utilization for periods before such a change
is computed against today's value.

## 429 versus 5xx

- **429:** `InvocationThrottles` counts throttles and excludes them from every other metric. Quota rejections are
  counted as client errors, not as throttles (RM).
- **5xx:** `InvocationServerErrors` covers all server-side errors. CloudWatch does not split it by status code, so the
  503 card shows "n/a" and gives the combined 5xx count. The dashboard never reports an exact 503 count.
