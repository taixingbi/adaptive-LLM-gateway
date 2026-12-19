# Architecture

```
            AWS (read-only, research account 751605536513, profile research-admin)
 ┌───────────────────────────────────────────────────────────────────────────────┐
 │ CloudWatch AWS/Bedrock   Service Quotas   Bedrock model catalog   STS         │
 └───────────────▲──────────────────▲───────────────▲─────────────────▲──────────┘
                 │ boto3 (allowlisted services; timeouts 5/15 s; 3 retries)
 ┌───────────────┴─────────────────────────────────────────────────────────────┐
 │ cloudwatch_reader.py   data access, discovery, thread-safe caches           │
 │ metrics.py             definitions, quota matching, aggregation, summaries  │
 │ server.py              127.0.0.1:8080, validation, JSON API, CSP            │
 └───────────────▲─────────────────────────────────────────────────────────────┘
                 │ HTTP/JSON (same origin; no credentials)
 ┌───────────────┴─────────────────────────────────────────────────────────────┐
 │ dashboard.html   one file: HTML + CSS + JS; polling, state, SVG charts      │
 └─────────────────────────────────────────────────────────────────────────────┘
```

There is no framework, no build step and no CDN. The server uses only the Python standard library plus boto3.

## Responsibilities

| Module | Owns | Does not do |
|---|---|---|
| `dashboard.html` | Controls, polling lifecycle, frontend state (bucket map, selection, hover), rendering | Metric math beyond formatting; AWS access |
| `server.py` | Routes, parameter validation, error-to-HTTP mapping, security headers (hash-based CSP, DNS-rebinding guard) | AWS calls (it delegates to the reader) |
| `cloudwatch_reader.py` | AWS reads, pagination, partial-result detection, caching, error classification | Metric definitions |
| `metrics.py` | Burndown table, quota matching, minute states, TPM/RPM/utilization, bucket and window aggregation | I/O |

`dashboard.html` has five documented sections:

1. Pure helpers, which are tested in node.
2. State, persistence and the API client.
3. The polling lifecycle and controls.
4. Status: the freshness pill and banners.
5. Rendering.

## Data-reader contract

The API layer (`server.Api`) calls only these reader methods. Any metrics store can implement them.

| Method | Returns |
|---|---|
| `identity()` | `{account, arn}`. Raises `SourceError(kind="credentials")` for a wrong account or root credentials. |
| `models(region)` | `[{model, active_3h}]` |
| `quotas(region, model)` | `{scope, tpm: {value, code, name} or None, rpm: …}` |
| `quota_history(region, code)` | `{available, requests: [{status, desired, created, last_updated}]}` |
| `minutes(region, model, start, end)` | `[Minute]`, one per period, with state `data`, `zero`, `pending` or `incomplete` |
| `latest(region, model)` | `{latest_data: Minute or None, current: Minute or None}` |
| `account_errors(region, start, end)` | Window totals of 429, 5xx and 4xx without a `ModelId` dimension |
| `status()` | `{last_success, last_error, calls}` |

Errors are raised as `SourceError(kind)`, where kind is one of `credentials`, `throttled`, `access_denied`, `network` or `source`. The server maps `throttled` to 503 with `Retry-After: 30`, and every other kind to 502.

### A future DynamoDB reader

The planned pipeline is CloudWatch, then a Lambda collector, then DynamoDB, then this API. Nothing in it is
implemented or deployed. A `DynamoDBReader` would implement the same contract:

- **Table:** partition key `"{region}#{model}"`, sort key `ts` (epoch seconds of the minute). Attributes are the raw
  CloudWatch sums under the names in `metrics.METRICS`, plus `reported` (the metrics that had a datapoint), `complete`
  (from the GetMetricData status) and `collected_at`.
- **`minutes()`:** one `Query` on the key with `ts BETWEEN :s AND :e`, paginated with `LastEvaluatedKey`. No scans.
  Rows go through `metrics.build_minutes` semantics, so zero, pending and incomplete keep their meaning. A missing row
  older than `SETTLE_S` is zero only if the collector recorded a complete run for that minute; otherwise it is
  `incomplete`.
- **`models()`:** a small item per region listing the collected models, written by the collector.
- **Quotas and identity:** unchanged (Service Quotas and STS).
- **Revisions:** the collector re-collects the last 15 minutes and overwrites items, so the API's
  (model, region, ts) dedupe still holds.

The frontend, the API endpoints and their JSON shapes stay the same, so `dashboard.html` needs no change.

## Request flow (one poll)

1. The browser asks for `/api/metrics` with `start` set to the newest bucket minus 15 minutes and `window_start` set to
   the window start, together with `/api/latest`. Every third poll it also asks for `/api/health`.
2. The server validates the parameters and the model, then calls `reader.minutes`:
   - finished periods come from the contiguous final cache, or from the settled rows of the recent read;
   - the last 15 minutes are re-read at most every 30 s.
3. `metrics.aggregate` builds the requested buckets and `metrics.summary` the whole-window figures. The account-wide
   error totals are cached for 2 minutes.
4. The browser merges the buckets by (model, region, ts), drops buckets older than the window, and re-renders. The hover
   readout stays on the same bucket.

## Polling and concurrency

- **One poll at a time.** The next poll is scheduled only after the previous one settles. Polls time out after 20 s.
- **Backoff:** 10, 20, 40, then 60 s after failures. A `Retry-After` from the server is honoured. A hidden tab polls
  every 60 s and refreshes immediately when it becomes visible again.
- **Changing region, model or range** aborts the request in flight and increments a generation counter, so late
  responses are dropped.
- **The server** (`ThreadingHTTPServer`) handles each request on its own thread. Reader caches are guarded by a global
  lock for dictionaries and by per-key locks for fetches, so concurrent tabs share one fetch per range (see
  `tests/test_regressions.py::test_d4`, `d10`).
- **Memory is bounded.** Cached periods older than 32 days are pruned, and the TTL cache keeps at most 256 entries.

## Security

- **Network:** binds `127.0.0.1` only. Requests whose `Host` is not `localhost:PORT` or `127.0.0.1:PORT` get 403
  (DNS-rebinding guard). Only GET is implemented.
- **Credentials** stay in the server process: the `research-admin` profile, i.e. the ResearchAdmin role. The server
  refuses other accounts and root ARNs, at startup and on every identity refresh (60 s).
- **Read-only access:** `ALLOWED_SERVICES = {cloudwatch, sts, service-quotas, bedrock}`. Requesting `bedrock-runtime`
  (or any other service) raises `PermissionError`, so the dashboard cannot invoke a model (tested).
- **Content Security Policy:**
  - `default-src 'none'; script-src 'sha256-…' 'sha256-…'; style-src 'sha256-…'; connect-src 'self'; img-src data:;
    base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.
  - The hashes are computed from `dashboard.html` on every request, so editing the file needs no manual step.
  - `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, and
    `Cache-Control: no-store`.
- **Remaining CSP limitations:**
  - Inline scripts are allowed by hash, not by origin. That is safe only while the file is trusted local code; anyone
    who can edit `dashboard.html` can run script in the page, but they already control the server.
  - The JS sets element styles through the CSSOM (`el.style.x = …`). CSP does not restrict that, so no
    `'unsafe-inline'` is needed.
  - Labels from the API are inserted with `textContent` only; the code has no `innerHTML`, which is tested.
  - There is no authentication: any local process or user on this machine can read the API. Do not bind it to another
    interface or expose it publicly.
