# Cost analysis

Only CloudWatch reads cost money. The dashboard creates no AWS resources.

| API | Price (us-east-1) | Used for |
|---|---|---|
| `GetMetricData` | $0.01 per 1,000 metrics requested. Never in the free tier ("these 3 operations are always charged", CloudWatch pricing page). Up to 5 statistics of one metric count as one; the dashboard requests only `Sum`. | Minute data, account-wide errors |
| `ListMetrics` | Standard API request: in the free tier of 1M requests per month, then $0.01 per 1,000 requests | Model discovery, every 10 min |
| Service Quotas, STS `GetCallerIdentity`, Bedrock `ListFoundationModels` | No charge | Quotas, identity, model catalog |

The $0.01 per 1,000 GetMetricData figure is the published us-east-1 list price. I could not read it from the
pricing-page text on 2026-12-19, so confirm it in the AWS pricing calculator. Every figure below scales linearly with
it.

## Dashboard refresh versus CloudWatch publication

The browser polls every 10 s, which only re-reads the server's cache. CloudWatch publishes 1-minute periods, so reading
it more often than about twice a minute adds cost without adding data. The server reads the recent 15-minute window at
most every 30 s (`RECENT_TTL_S`). History is cached and never re-read. Region-wide error totals are re-read every
2 minutes.

## Steady state per selection (one region and model, any number of tabs)

These rates were measured with the synthetic fake by simulating 10 minutes of 10-s polls
(`tests/test_regressions.py::test_d12`, and the same simulation against commit `b67e9cd` for "before").

| Situation | GetMetricData calls per min | Metrics per min | Per 24 h | Per 7 days | Per 30 days |
|---|---|---|---|---|---|
| Before this review (`b67e9cd`) | 4 | 32 | $0.46 | $3.23 | $13.82 |
| **Now, tab visible** | 2 + 0.5 | 17.5 | **$0.25** | **$1.76** | **$7.56** |
| Now, tab hidden (60-s polls) | 1 + 0.5 | 9.5 | $0.14 | $0.96 | $4.10 |
| Server running, no browser open | 0 | 0 | $0 | $0 | $0 |

How the per-day figures are computed: metrics per minute × 1,440 / 1,000 × $0.01. For example, 17.5 metrics per minute
gives 25,200 metrics, or $0.252, per day.

- **Several tabs with the same selection** share the server cache, so the cost does not grow (tested in
  `test_d10_concurrent_tabs_bounded_cloudwatch_calls`).
- **Each additional selection watched at the same time**, for example a second model in another tab, adds the same
  amount again.
- **Selection changes and first loads** are one-off: a 1m view is about 3 calls × 8 metrics, roughly $0.0003.
- **`ListMetrics`** costs 3 regions × 2 calls every 10 min, which is 864 per day or about 26,000 per month. That is in
  the free tier, or $0.26 per month without it.

## What changed in this review

| Change | Effect |
|---|---|
| Recent window cache 20 s → 30 s | 3 → 2 recent reads per minute |
| The final range grows from rows already read (`HINT_MAX_AGE_S`) instead of a new query each minute | −8 metrics per minute |
| Account-wide errors added, with a stable 2-min cache key | +1.5 metrics per minute |
| Hidden tab polls at 60 s | about −45% while hidden |
| Service Quotas page size 100 | 138 → 28 pages per refresh (no cost; the first page load drops from about 18 s to 2 s with the warm-up) |

## Live validation cost in this review

These were roughly 60 GetMetricData calls × 8 metrics or fewer: the live suite, run three times, the
ModelId-versus-ProjectId check, and the screenshots. That comes to about 500 metrics, or about $0.005.
