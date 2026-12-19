#!/usr/bin/env bash
# P3.1 A4 campaign launcher: systemd p31-campaign.service (User=ec2-user), runs at every boot.
#
# Does nothing (idle dead-man only) unless the launch-gate Lambda created s3://$BUCKET/control/launch.lock and neither
# status/campaign_done.json nor status/campaign_halted.json exists. Then: dead-man to the planned end, integrity checks
# against the state the gate evaluated, the A4 ledger fix (once), tests, the runner's own preflight (read-only, no
# Bedrock), and `p31.runner campaign`, which resumes from sessions.jsonl and runs only unrun sessions at their frozen
# (A4-rescheduled) times. Any failure writes status/campaign_halted.json (blocks every later boot until a human clears
# it), syncs all evidence to S3 and stops the instance. The scientific protocol and the runner are not modified.
set -uo pipefail
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
BUCKET=p31-campaign-751605536513-use1
B=s3://$BUCKET
OPS=/home/ec2-user/p31-ops
R=/home/ec2-user/papers/p3_1_workload_capacity
D=$R/experiments/runs/p3_1
LOG=$D/launcher.log
END_UTC="2026-12-22T06:30:00Z"        # Tue 01:30 America/New_York (plan run_end_ts); last session s59 at 23:40 ET
IDLE_DEADMAN_MIN=120
DRY=${P31_LAUNCH_DRY:-0}              # 1: verification only (integrity, ledger fix on a temp copy, tests, preflight); no
                                      #    lock needed, no markers, no ledger change, no shutdown, no campaign
mkdir -p "$D"
log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
metric() { aws cloudwatch put-metric-data --namespace P31/Campaign --metric-name "$1" --value "$2" >/dev/null 2>&1 || log "metric $1 failed"; }
status() {  # state detail
  python3.11 -c 'import json,sys,datetime; print(json.dumps({"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),"state":sys.argv[1],"detail":sys.argv[2]}))' "$1" "$2" \
    | aws s3 cp - "$B/status/ec2_status.json" >/dev/null 2>&1 || log "status upload failed"
  metric "State_$1" 1
}
s3_has() { aws s3api head-object --bucket "$BUCKET" --key "$1" >/dev/null 2>&1; }
deviation() {  # what action
  python3.11 -c 'import json,sys,datetime; print(json.dumps({"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),"stage":"campaign","what":sys.argv[1],"action":sys.argv[2]}))' "$1" "$2" >> "$D/deviations.jsonl"
}
finish() {  # state reason minutes_to_stop
  log "$1: $2"
  if [ "$DRY" = 1 ]; then log "DRY RUN: would write status/campaign_$1.json, sync and stop"; exit 1; fi
  python3.11 -c 'import json,sys,datetime; print(json.dumps({"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),"reason":sys.argv[1]}))' "$2" \
    | aws s3 cp - "$B/status/campaign_$1.json" >/dev/null 2>&1 || log "marker upload failed"
  status "$1" "$2"
  P31_FORCE_SYNC=1 "$OPS/p31_sync.sh" || log "final sync failed"
  sudo shutdown -h "+${3:-5}" "p31 campaign $1" ; exit 0
}

log "boot: launcher start (pid $$, dry=$DRY)"
exec 9>/tmp/p31-campaign.lock
flock -n 9 || { log "another launcher holds the lock; exit"; exit 0; }

# 1. authorization: the launch lock written by the gate Lambda (retry for transient network errors)
auth=0
for _ in 1 2 3 4 5 6; do s3_has control/launch.lock && { auth=1; break; }; sleep 10; done
if [ "$DRY" = 1 ]; then log "DRY RUN: authorization skipped (lock present: $auth)"
elif [ "$auth" != 1 ]; then
  log "no launch lock: boot not authorized for the campaign; idle (dead-man ${IDLE_DEADMAN_MIN} min)"
  sudo shutdown -h "+$IDLE_DEADMAN_MIN" "p31 idle dead-man" ; status idle "no launch lock"; exit 0
fi
[ "$DRY" = 1 ] || for m in status/campaign_done.json status/campaign_halted.json; do
  if s3_has "$m"; then log "$m present: nothing to do (dead-man ${IDLE_DEADMAN_MIN} min)"; sudo shutdown -h "+$IDLE_DEADMAN_MIN" "p31 idle dead-man"; exit 0; fi
done
pgrep -u ec2-user -f "p31.runner campaign" >/dev/null && finish halted "a campaign runner is already running (duplicate launch refused)"

# 2. dead-man to the planned end of the run
mins=$(( ( $(date -d "$END_UTC" +%s) - $(date +%s) ) / 60 ))
[ "$mins" -gt 10 ] || finish halted "past the planned end ($END_UTC)"
if [ "$DRY" = 1 ]; then log "DRY RUN: dead-man would be armed for $mins min"; else
  sudo shutdown -h "+$mins" "p31 dead-man (planned end $END_UTC)"
  log "dead-man armed: stop in $mins min"
  status starting "authorized boot; checks running"
fi

# 3. integrity: the files on EBS are the ones the gate evaluated (ledger only until the A4 fix is applied)
T=$(mktemp -d)
aws s3 cp "$B/state/reschedule.json" "$T/r" >/dev/null && cmp -s "$T/r" "$D/reschedule.json" || finish halted "reschedule.json on EBS differs from the gated copy"
aws s3 cp "$B/state/sessions.jsonl" "$T/s" >/dev/null || finish halted "cannot read gated sessions.jsonl"
head -c "$(stat -c %s "$T/s")" "$D/sessions.jsonl" | cmp -s - "$T/s" || finish halted "sessions.jsonl on EBS does not extend the gated copy"
if ! grep -q '"kind": "A4_ledger_fix"' "$D/ledger.json"; then
  aws s3 cp "$B/state/ledger.json" "$T/l" >/dev/null && cmp -s "$T/l" "$D/ledger.json" || finish halted "ledger.json on EBS differs from the gated copy"
  # 4. A4(a) ledger fix, exactly once: EC2 counted as 48 h at restart; infra reserve booked; cap and guards unchanged
  L="$D/ledger.json"
  if [ "$DRY" = 1 ]; then cp "$D/ledger.json" "$T/ledger_dry.json"; L="$T/ledger_dry.json"
  else cp "$D/ledger.json" "$D/ledger_before_A4_$(date -u +%Y%m%dT%H%MZ).json"; fi
  python3.11 - "$L" <<'EOF' || finish halted "A4 ledger fix failed"
import json, sys, datetime as dt
p = sys.argv[1]; s = json.load(open(p)); now = dt.datetime.now(dt.timezone.utc)
old = s["ec2_started_utc"]
s["ec2_started_utc"] = (now - dt.timedelta(hours=48)).isoformat()
s["cloudwatch_usd"] += 0.50
s["events"].append({"utc": now.isoformat(), "kind": "A4_ledger_fix", "ec2_started_utc_old": old,
                    "ec2_started_utc_new": s["ec2_started_utc"], "infra_reserve_usd_added_to_cloudwatch_usd": 0.50,
                    "why": "amendment A4(a): EC2 counted as 48 h (actual ~41 h + margin); scheduling infra reserve"})
tmp = p + ".tmp"; open(tmp, "w").write(json.dumps(s, indent=1, default=str)); __import__("os").replace(tmp, p)
EOF
  if [ "$DRY" = 1 ]; then
    python3.11 -c 'import json,sys; s=json.load(open(sys.argv[1])); e=s["events"][-1]; print("DRY ledger fix:", e["ec2_started_utc_new"], "cw_usd", round(s["cloudwatch_usd"],3))' "$L" | tee -a "$LOG"
  else
  deviation "A4 resumption launched by the AWS launch gate (EventBridge Scheduler -> Lambda -> EC2 systemd) instead of an operator; ledger EC2 start set to now-48h and \$0.50 scheduling-infra reserve booked" \
            "runner unchanged; resumes from sessions.jsonl; only the 14 A4 sessions are unrun"
  log "A4 ledger fix applied"
  fi
fi

# 5. tests and the runner's own preflight (reads only: identity, quotas, rolling usage, other traffic, clock)
cd "$R" || finish halted "repo missing"
python3.11 -m pytest -q -k "not figures" >> "$LOG" 2>&1 || finish halted "unit tests failed"
pf="$D/preflight_A4_$([ "$DRY" = 1 ] && echo dryrun || echo launch)_$(date -u +%Y%m%dT%H%MZ).json"
python3.11 -m p31.runner preflight > "$pf" 2>> "$LOG" || finish halted "preflight failed (see $(basename "$pf"))"
log "preflight ok"
if [ "$DRY" = 1 ]; then log "DRY RUN complete: all pre-campaign steps passed; campaign NOT started"; exit 0; fi

# 6. campaign (resumable; the runner's ledger guard, approval re-check and hard stops are all in force)
status running "campaign runner started"
metric CampaignRunning 1
python3.11 -u -m p31.runner campaign >> "$D/campaign.log" 2>&1
rc=$?
metric CampaignRunning 0
log "runner exit $rc"
open=$(python3.11 - "$D" <<'EOF'
import json, sys
d = sys.argv[1]
rs = {int(i) for i in json.load(open(f"{d}/reschedule.json"))["start_ts"]}
rows = [json.loads(l) for l in open(f"{d}/sessions.jsonl") if l.strip()]
done = {r["index"] for r in rows if r["index"] not in rs or r.get("rescheduled")}
print(len(set(range(72)) - done))
EOF
)
if [ "$rc" = 0 ] && [ "$open" = 0 ]; then finish done "all 72 sessions resolved (runner exit 0)" 10; fi
finish halted "runner exit $rc, $open sessions unresolved; see campaign.log"
