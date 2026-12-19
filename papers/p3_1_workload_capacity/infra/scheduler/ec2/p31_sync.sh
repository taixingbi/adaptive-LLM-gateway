#!/usr/bin/env bash
# P3.1 checkpoint + status: systemd p31-sync.timer (every 5 min) and the launcher's final sync.
# Copies the run directory to s3://BUCKET/runs/p3_1/ (raw traces, logs, ledger, deviations; additive, never deletes)
# and publishes status metrics to CloudWatch namespace P31/Campaign.
# Measurement protection: while a session is running (heartbeat stage "campaign: running") the upload is skipped so
# the client's CPU is not shared with the dispatch processes; P31_FORCE_SYNC=1 overrides (used after the runner exits).
set -uo pipefail
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
B=s3://p31-campaign-751605536513-use1
D=/home/ec2-user/papers/p3_1_workload_capacity/experiments/runs/p3_1
[ -d "$D" ] || exit 0
read -r stage age done_a4 usd < <(python3.11 - "$D" <<'EOF'
import json, sys, time
d = sys.argv[1]
try:
    hb = json.load(open(f"{d}/heartbeat.json")); stage = (hb.get("stage") or "none").replace(" ", "_"); age = int(time.time() - hb["ts"])
except Exception:
    stage, age = "none", -1
try:
    rows = [json.loads(l) for l in open(f"{d}/sessions.jsonl") if l.strip()]
    n = sum(1 for r in rows if r.get("rescheduled") and r["status"] == "completed")
except Exception:
    n = -1
try:
    l = json.load(open(f"{d}/ledger.json")); usd = round(l["bedrock_usd"] + l["cloudwatch_usd"], 4)
except Exception:
    usd = -1
print(stage, age, n, usd)
EOF
)
aws cloudwatch put-metric-data --namespace P31/Campaign --metric-data \
  "MetricName=HeartbeatAgeS,Value=$age" "MetricName=A4SessionsCompleted,Value=$done_a4" "MetricName=LedgerBedrockCwUSD,Value=$usd" \
  >/dev/null 2>&1 || echo "metrics failed"
if [ "$stage" = "campaign:_running" ] && [ "${P31_FORCE_SYNC:-0}" != 1 ]; then exit 0; fi
nice -n 19 aws s3 sync "$D" "$B/runs/p3_1/" --only-show-errors --exclude "*.tmp" && \
  date -u +%FT%TZ | aws s3 cp - "$B/status/last_sync.txt" >/dev/null 2>&1
