# P0: Evidence preservation and audit of the 336 HTTP 503 errors

Date: 2026-12-05, about 15:00–16:30 New York time (EST). Data: window-2 raw traces (07:32–13:10 EST).
Status: every number here is **exploratory**. It describes data that was not collected to test the 503 question, and it is not reused as confirmatory evidence in E1-R.

Reproduce:

```bash
python -m slc.capacity.evidence verify       # raw files unchanged vs. the manifest
python -m slc.capacity.audit                 # -> experiments/summaries/capacity/p0_503_audit.json
python -m slc.capacity.cw_reconcile compare  # offline; `fetch` re-reads CloudWatch (< $0.001)
python -c "import json; from slc.capacity import figures as f; a=json.load(open('experiments/summaries/capacity/p0_503_audit.json')); f.p0_timeline(a); f.p0_workers(a)"
```

## 1. Preservation

| Item | Where | Check |
|---|---|---|
| Raw traces, window 1 + 2 (git-ignored, 257 MB, 33 files) | `experiments/runs/reservation/aws/overnight/` | Made read-only (`chmod -R a-w`) |
| Per-file sha256, size and line count | `experiments/evidence/window2_raw_manifest.json` (tracked) | `python -m slc.capacity.evidence verify` → no missing or changed files; also a regression test |
| Compressed archive of `experiments/runs/reservation/` (synthetic runs left out) | `experiments/archive/reservation_aws_window2_20261205.tar.gz` (21 MB, git-ignored) | sha256 `b0a28c8f…48eb8` in the tracked `.sha256` file |
| Code, report, figures and configs at the end of window 2 | local commit `df4e011`, tag `checkpoint/window2-evidence-20261205` | Not pushed |
| Pre-declared conclusions | `docs/OVERNIGHT_RESEARCH_REPORT.md` (§5 formal E1-L verdict, §6 exploratory 503) | Unchanged; an addendum points here |

The new campaign writes to `experiments/runs/capacity/` and uses its own ledger. It never writes to the window-2 directory.

## 2. Where the 336 errors are (census of every raw request and warm-up file)

| File | Records | Capacity 503s |
|---|---|---|
| `E1L_formal_mp/requests.jsonl` | 113,470 | 250, all conditioners with max_tokens 10,000 |
| `E1L_ladder_mp/x2.0/requests.jsonl` | 6,484 | 84, all conditioners with max_tokens 10,000 |
| `E1L_ladder_mp/x1.2/requests.jsonl` | 4,052 | 2, both conditioners with max_tokens 10,000 |
| Every warm-up file (129,206 zero-token calls rejected with ValidationException) | — | 0 |
| S1, S2, S3, S3b (single sequential calls, including five max_tokens 10,000 calls in S2, or bursts at max_tokens 128) | — | 0 |
| **Total** | | **336** |

- No 128-token request got a 503, including the 128-token probes sent from the same processes during the same high-max_tokens bursts.
- In the three "during" M_hi trials that had 503s, every probe started before the last conditioner 503 returned. 0 of those 300 probes got a 503, including in `ladder2.0-r2`, where 5.5% of conditioners did.
- The probes are not an independent client, so this is suggestive only. E2 tests the question properly.

## 3. What each 503 record shows (provenance)

- **HTTP status and message:** all 336 have HTTP status 503 from the ConverseStream error response, `ServiceUnavailableException`, and the same message: "Service capacity limit has been reached. Please try again later."
- **No stream started:** none has a first token or usage tokens. Every one was rejected before streaming began.
- **No hidden retries:** all have `retry_count` 0 (SDK retries were disabled).
- **Not instant rejections:** time to the 503 was median 3.55 s, p10 3.09 s, p90 7.07 s, min 1.14 s. Successful conditioners in the same bursts took median 4.87 s end to end.
- **Request IDs were not recorded.** The client read `x-amzn-RequestId` only on success, so individual 503s cannot be matched to AWS-side records. This is fixed for the new campaign: `client.py` now records the request ID and the `x-amz*` response headers on every call, and the dispatcher records the worker-process index.

**Cross-check against Bedrock's own counters.** `AWS/Bedrock InvocationServerErrors` (us-east-1, `ModelId = us.amazon.nova-micro-v1:0`, 60 s Sum) gives 336 for the window, the same at account level. Per minute it matches the client-side 503 count exactly in all 14 minutes with 503s, from 2 to 83 per minute, and it is 0 in every other minute. Bedrock recorded every client-observed capacity 503 as a server error, and no server errors occurred that the client missed. Source: `experiments/summaries/capacity/p0_cw_reconcile.json`.

## 4. Client transport errors are not counted as 503s

| Error | Count | HTTP status recorded |
|---|---|---|
| EndpointConnectionError | 5,739 | none (no response) |
| SSLError | 46 | none |
| ReadTimeoutError | 26 | none |
| ServiceUnavailableException | 336 | 503 |
| ModelErrorException | 4 (one M_lo trial) | 424 |
| ThrottlingException ("Too many requests", RPM) | 1 | 429 |

- The 503 metric selects only `ServiceUnavailableException` records. No transport error carries an HTTP status, and no 503 record is a transport error.
- Transport errors (5,811) hit both arms: 3,214 M_hi and 2,597 M_lo conditioners.
- Six M_hi and eight M_lo trials lost more than 5% of their conditioners to transport errors. The worst was `formal-r4-30.0-M_hi`, with 578 of 1,521.

## 5. Denominators behind the "0.57 pp"

The reported figure is the mean of 39 paired differences in the *conditioner* 503 share. Those 39 pairs are 35 formal pairs plus 4 ladder pairs, and they include the pair whose M_hi trial was excluded (`formal-r1-during`). That trial had 0 503s.

| Definition | Pairs | Mean difference | t 95% CI | Hi > Lo / Lo > Hi | Sign test p | Pooled 503 / requests (M_hi vs M_lo) |
|---|---|---|---|---|---|---|
| V0 as reported: conditioners, ladder + formal | 39 | 0.57 pp | [0.14, 0.99] | 14 / 0 | 1.2e-4 | 336/58,103 vs 0/58,103 |
| V1 all offered inference requests (conditioners + probes) | 39 | 0.53 pp | [0.14, 0.93] | 14 / 0 | 1.2e-4 | 336/62,003 vs 0/62,003 |
| V2 conditioners that reached Bedrock (transport errors removed) | 39 | 0.57 pp | [0.15, 1.00] | 14 / 0 | 1.2e-4 | 336/54,889 vs 0/55,506 |
| V3 formal only, excluded pair removed | 34 | 0.48 pp | [0.10, 0.87] | 11 / 0 | 9.8e-4 | 250/51,714 vs 0/51,714 |
| V4 = V3 with the reached denominator | 34 | 0.49 pp | [0.10, 0.88] | 11 / 0 | 9.8e-4 | 250/48,500 vs 0/49,117 |

- The direction does not depend on the denominator. The size runs from 0.48 to 0.57 pp. The pooled risk difference with a paired-cluster bootstrap CI is 0.58 pp [0.21, 1.03] for V0 and 0.48 pp [0.16, 0.88] for V3.
- Relative risk cannot be estimated: there were no control events.
- The reported t-interval (0.16–0.98 in the overnight report) is a normal-theory interval on very skewed, zero-inflated differences. The bootstrap intervals above are the better summary.

## 6. Concentration and associations (M_hi trials)

- **Highly clustered.** 14 of 39 M_hi trials had any 503. The three largest (83, 72, 56) hold 63% of all 503s. Per-trial counts are 46 times more variable than if each request failed independently (dispersion index 46). The request is therefore the wrong statistical unit; the trial is the unit.
- **Probe delay is irrelevant.** Conditioner bursts are identical in every delay cell (only the probe release changes), so 503s by delay cell are 39 replicates of one burst, not a delay effect.
- **Run order.** Spearman ρ between a trial's 503 count and run order is −0.24: somewhat more 503s in the morning (08:20–09:00 EST: 83, 28, 14, 72). With one day of data, provider-side load over the day cannot be separated from anything else. E1-R therefore blocks treatments together and spreads blocks over two sessions.
- **No clear link to the burst itself.** ρ is 0.07 with dispatch spread, −0.10 with conditioner transport errors and 0.13 with warm-up transport errors.
- **Clustered by worker process.** Each of the 8 dispatcher processes has its own boto3 client and connection pool. In 4 of the 9 trials with at least 5 503s, the 503s are far from uniform across processes (Monte Carlo p ≤ 0.004). In `formal-r2-1.0-M_hi`, for example, all 31 sit in 4 of the 8 processes. The pooled χ² across trials is 19.9 (7 df).
  - **Interpretation, a hypothesis only:** capacity rejections may depend on which connection or front-end path a request uses. Nothing here says what that path is inside AWS, and no internal mechanism is inferred.
  - **Consequence for E1-R:** every arm uses the same connection preparation, the process index is recorded, and process becomes a secondary analysis factor.
- **No position effect within the burst.** 503s start at the same offsets as other conditioners: median 0.13 s vs 0.12 s after fire.

Figures: `experiments/plots/capacity/p0_503_by_trial_time.png`, `experiments/plots/capacity/p0_503_by_worker.png`.

## 7. Other findings that affect interpretation

- **The dispatch rule checked only "during" trials.** Three more formal trials exceeded a 0.5 s dispatch spread and were not excluded under the pre-declared rule: `formal-r1-60.0-M_lo` (7.26 s), `formal-r1-60.0-M_hi` (15.27 s) and `formal-r2-60.0-M_lo` (0.87 s). None had a 503. E1-R applies one outcome-blind validity rule to every trial and arm.
- **ModelErrorException (424) is its own error class.** Four occurred in one M_lo trial. These are a different provider error, not capacity 503s, and E1-R reports them as "unknown provider errors".
- **Planning inputs** (formal, valid trials): 32% of M_hi trials had any 503 (11/34), against 0/35 M_lo. The share among positive trials was 0.13–4.7%, mean 1.5%. The between-trial SD of the M_hi share was 1.1 pp.

## 8. Conclusions carried forward

1. The 336 errors are real provider-side capacity rejections. Bedrock's own server-error counter confirms them exactly, they are separate from transport errors, and none was retried.
2. In window 2, all occurred in max_tokens 10,000 conditioner bursts. None occurred in matched max_tokens 128 bursts, or in 128-token probes sent at the same time.
3. The effect is episodic: a few trials have many 503s and most have none. It may be time-dependent, and it clusters by connection pool within a trial. Its size (0.5–0.6 pp averaged over trials) is uncertain to about a factor of three.
4. All of this is exploratory. E1-R is the independent, pre-registered test (`docs/E1R_PREREGISTRATION.md`).
