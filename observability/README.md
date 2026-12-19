# Bedrock Observability (local dashboard)

A local, read-only dashboard of Amazon Bedrock **quota usage** per model and region, for the personal research account
(751605536513).

```
bash observability/start_dashboard.sh        # http://localhost:8080   (OPEN_BROWSER=0 to skip opening a browser)
```

```
CloudWatch AWS/Bedrock + Service Quotas + Bedrock model catalog     (read-only, profile research-admin)
        ↓  cloudwatch_reader.py   caching, discovery, error classification
        ↓  metrics.py             definitions, aggregation, summaries
server.py   127.0.0.1:8080, Python stdlib HTTP server, JSON API
        ↓
dashboard.html   one self-contained file (HTML + CSS + JS), no framework, no CDN, no build
```

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Responsibilities, the data-reader contract, a future DynamoDB reader, concurrency, security and CSP |
| [docs/METRIC_DEFINITIONS.md](docs/METRIC_DEFINITIONS.md) | Every metric with its AWS source, the burndown table, zero/pending/incomplete states, quotas, 429 vs 5xx |
| [docs/COST_ANALYSIS.md](docs/COST_ANALYSIS.md) | CloudWatch cost for 24 h, 7 days and 30 days of use, and refresh vs publication frequency |

## Why CloudWatch, not DynamoDB

The original spec asked to reuse an existing DynamoDB metrics table. None exists in the account: the only table is
`tiny-mipp-jobs`, another project's job log. On 2026-12-19 the owner chose to read the same metrics from CloudWatch.
The API depends only on a small reader contract, so a future `CloudWatch → Lambda → DynamoDB` pipeline can replace
`cloudwatch_reader.py` without touching the frontend (see ARCHITECTURE.md). That pipeline is not implemented or
deployed.

## What it shows

| Item | Notes |
|---|---|
| Header | Region and model/inference-profile selectors, auto-refresh, last-updated time, freshness pill (Live, Idle, Stale, Source error) |
| Ranges | 15m and 1h in 1-min buckets, 1d in 5-min, 1w in 30-min, 1m in 1-h. Times in America/New_York; UTC inside. |
| Cards | Current TPM usage, applied TPM quota (with change history), TPM utilization (and peak), current RPM, applied RPM quota, RPM utilization, 429 throttles (this model and all models in the region), 503 (n/a, with the combined 5xx count) |
| Charts | TPM (average, peak, quota line); RPM (average, peak, quota line); token composition (input, cache-write, output, output × burndown); quota utilization; errors (429, 5xx, 4xx) |
| Interaction | Crosshair tooltip on hover or arrow keys, which survives refreshes. Light and dark mode. Responsive layout. Data table view. |

Key definitions:

- **TPM quota usage** = input + cache-write + output × burndown. This is consumption at the end of each request: not the
  in-flight reservation (input + max_tokens) that drives throttling, and not the limit.
- **Burndown rates** come only from AWS documentation. An undocumented model, such as a new Claude, uses CloudWatch's
  `EstimatedTPMQuotaUsage`, and the dashboard reports the rate that estimate implies.
- **Quota utilization** is not GPU or serving-capacity utilization.
- **Missing data is never drawn as zero.** Periods not yet published, or returned partially by CloudWatch, are grey
  bands. Zero is inferred only from a complete response for a period more than 5 minutes old.
- **503 cannot be counted:** CloudWatch reports all 5xx combined.

## API

| Endpoint | |
|---|---|
| `GET /` | dashboard.html, with a hash-based CSP |
| `GET /api/models` | Regions, model ids, active in the last 3 h, burndown rate and source |
| `GET /api/metrics?model&region&start&end&resolution[&window_start][&raw=1]` | Buckets for [start, end). With `window_start`, also `summary`, `account_errors` and `quota_history` for the whole window. Times are epoch seconds or ISO with an offset; resolution is 60/300/1800/3600 or 15m/1h/1d/1w/1m. |
| `GET /api/latest?model&region` | Latest minute with data, and the latest settled minute |
| `GET /api/health[?model&region]` | Identity and account check, freshness, last source error, AWS call counters |

Errors: 400 for bad parameters; 502 when the source is unavailable (`kind`: `credentials`, `network`,
`access_denied`, `source`); 503 with `Retry-After: 30` when AWS throttles; 403 for a foreign `Host` header. The
endpoints and fields from the first version are unchanged; `window_start`, `summary`, `account_errors`,
`quota_history`, `kind` and the `incomplete` state are additions.

## Safety

- Read-only. The reader refuses to create any client outside cloudwatch, sts, service-quotas and bedrock, so it cannot
  create `bedrock-runtime` and cannot invoke a model.
- Credentials stay on the server. It refuses root credentials and accounts other than 751605536513.
- Binds 127.0.0.1 only. There is no authentication, so never expose it.

## Tests

```
python3 -m pytest -q observability/tests                                    # offline, synthetic fixtures (78 tests)
OBS_LIVE=1 python3 -m pytest -q observability/tests/test_live.py            # read-only, real CloudWatch (~$0.001)
```

The tests cover:

- **Metrics:** definitions, the burndown table, quota matching, all five ranges, aggregation (average, peak and
  minimum kept; a bucket is never a sum of minute TPMs), and zero, pending and incomplete data.
- **Reader:** pagination, incremental reads and revisions, 5-min retention, thread safety, bounded memory, and
  steady-state CloudWatch cost.
- **Failures:** expired credentials, throttling, root identity, empty catalogs, missing quotas, partial responses, and
  concurrent tabs.
- **Security:** the CSP hashes, the Host guard, and that no inference client can be created.
- **Frontend:** the browser polling logic in node (merge and dedupe, backoff, hidden-tab delay), and a real render in
  headless Chrome.
