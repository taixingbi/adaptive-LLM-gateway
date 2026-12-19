# Bedrock Observability (local dashboard)

A local, read-only dashboard of Amazon Bedrock quota usage per model and region, for the personal research account
(751605536513).

```
bash observability/start_dashboard.sh        # http://localhost:8080
```

```
CloudWatch AWS/Bedrock (+ Service Quotas, Bedrock model catalog)
        ↓  boto3, read-only, profile research-admin
server.py  (127.0.0.1:8080, Python stdlib HTTP server)
        ↓  JSON
dashboard.html  (one self-contained file: HTML + CSS + JS, no CDN, no build)
```

## Data source: CloudWatch, not DynamoDB

The original spec asked to reuse an existing DynamoDB metrics table. No such table exists in the account: the only
table is `tiny-mipp-jobs` (another project's provisioning log), and the gateway's Terraform tables were never
deployed. On 2026-12-19 the owner decided to read the same metrics from CloudWatch, where Bedrock publishes them.
Nothing was created in AWS, and no IAM changed. The reader sits behind a small interface (`minutes`, `models`,
`quotas`, `latest`), so a DynamoDB reader can replace `cloudwatch_reader.py` later.

AWS calls (all reads): `sts:GetCallerIdentity`, `cloudwatch:ListMetrics`, `cloudwatch:GetMetricData`,
`servicequotas:ListServiceQuotas`, `bedrock:ListFoundationModels`. The dashboard never calls Bedrock inference.

## Metrics

| Field | Source |
|---|---|
| RPM | `Invocations` per minute |
| Input / output tokens | `InputTokenCount`, `OutputTokenCount` |
| Cache-write input tokens | `CacheWriteInputTokenCount`. Bedrock publishes it only when prompt caching is used, so "not reported" counts as 0. |
| TPM quota usage | `Input + CacheWrite + Output × BurndownRate` (computed) |
| CloudWatch estimate | `EstimatedTPMQuotaUsage`, shown as a cross-check |
| Burndown rate | 5 for Anthropic Claude 3.7 and later; 1 for every other model |
| Applied TPM / RPM quota | Service Quotas, matched by exact name: `<scope> model inference tokens/requests per minute for <Provider> <Model>`, where scope comes from the id prefix (`us.` gives Cross-region, `global.` gives Global cross-region, no prefix gives On-demand) |
| 429 throttles | `InvocationThrottles` |
| Server errors | `InvocationServerErrors`. CloudWatch reports 5xx combined, so 503s cannot be shown separately (the 503 card says so). |
| Client errors | `InvocationClientErrors` |

TPM quota usage is the consumption counted after a request finishes. It is not the reservation held while a request
is in flight (input + max_tokens), and it is not the configured limit; the applied quota is drawn as its own reference
line.

Each model uses its account-wide series (`ModelId` dimension only); the `ProjectId` breakdown is ignored.

## Aggregation

| Range | Window | Bucket |
|---|---|---|
| 15m | 15 minutes | 1 minute |
| 1h | 1 hour (default) | 1 minute |
| 1d | 24 hours | 5 minutes |
| 1w | 7 days | 30 minutes |
| 1m | 30 days | 1 hour |

Each bucket keeps the average, maximum and minimum of the one-minute TPM and RPM. A bucket is never the sum of its
minute TPMs. Token composition is the average tokens per minute. Error counts are summed. The one-minute records are
unchanged (`/api/metrics?...&raw=1`).

CloudWatch keeps 1-minute data for 15 days, so the 30-day range uses 5-minute data for its first 15 days. In those
hours the peak is the highest 5-minute average, which can be lower than the true one-minute peak; the chart subtitle
says so.

## Zero, missing and stale

- **Zero:** CloudWatch publishes nothing for a minute without invocations. A minute more than 5 minutes old with no
  datapoint is recorded as zero usage.
- **Pending:** a newer minute with no datapoint is pending, not zero. It shows as a grey band, with no line.
- **Revisions:** each poll re-reads the last 15 minutes. A late CloudWatch correction replaces the earlier value,
  deduplicated by (model, region, timestamp) on both server and client.
- **Freshness pill:**
  - *Live*: data in the last ~6 minutes.
  - *Idle*: the source is healthy but there is no recent traffic.
  - *Stale*: no successful update for more than 30 s; a warning banner appears.
  - *Source error*: CloudWatch could not be read.

## Polling

The page polls every 10 s, re-requesting only from the newest bucket minus 15 minutes. Polls never overlap: one
request at a time, and the next poll is scheduled only after the previous one finishes. Each poll times out after
20 s. After a failure the interval backs off (10, 20, 40, 60 s) and polling resumes on its own. Region, model and range
are kept in the URL and in localStorage. On the server, finished minutes older than 15 minutes are cached, and the
recent window is cached for 20 s, so a 10-s poll costs at most about 3 CloudWatch reads per minute (8 metrics each).

## API

| Endpoint | |
|---|---|
| `GET /` | dashboard.html |
| `GET /api/models` | regions, model ids, active in last 3 h, burndown rate |
| `GET /api/metrics?model&region&start&end&resolution[&raw=1]` | buckets (start/end: epoch s or ISO with an offset; resolution: 60/300/1800/3600 or 15m/1h/1d/1w/1m) |
| `GET /api/latest?model&region` | latest minute with data, and the latest settled minute |
| `GET /api/health[?model&region]` | identity and account check, source status, data freshness |

Errors: 400 for bad parameters, 502 when CloudWatch is unavailable, 403 for a foreign `Host` header (DNS-rebinding
guard). The server binds 127.0.0.1 only, and credentials never reach the browser. On startup it refuses any account
other than 751605536513 and refuses root credentials.

## Tests

```
python3 -m pytest -q observability/tests                                   # offline, synthetic fixtures
OBS_LIVE=1 python3 -m pytest -q observability/tests/test_live.py           # read-only, real CloudWatch records
```

The offline tests cover: burndown rates, TPM and RPM utilization, quota matching, zero vs pending, aggregation for all
five ranges, pagination, incremental reads, revisions, 5-minute retention, API validation and errors, the host guard,
the client merge/dedupe/backoff logic (run in node), and a headless-Chrome render. The live tests use real P3.1 Nova
Micro records (Dec 14, 2026): the computed TPM usage matches CloudWatch's `EstimatedTPMQuotaUsage` within 2%.
