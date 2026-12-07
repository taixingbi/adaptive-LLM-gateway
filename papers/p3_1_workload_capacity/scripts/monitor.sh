#!/usr/bin/env bash
# P3.1 monitor (run on the Mac; safe to restart at any time, e.g. after a reboot). One line per event on stdout.
#   scripts/monitor.sh [interval_s=60] [checkpoint_every_s=1200]
# Liveness: heartbeat.json (rewritten every 15 s by the runner) must be younger than 120 s AND its pid alive
# (`kill -0 <pid>` on the host). This replaces P3.0's `pgrep -f`, which matched the monitor's own ssh command line.
# Events: new step/session records (status, other traffic), stale heartbeat, dead pid, runner exit, ssh failures.
# Checkpoint: rsync of the run directory every checkpoint_every_s (append-only; never deletes on the Mac).
set -u
INT=${1:-60}; CK=${2:-1200}
HERE=$(cd "$(dirname "$0")/.." && pwd)
RUN=papers/p3_1_workload_capacity/experiments/runs/p3_1
LOG="$HERE/experiments/monitor"; mkdir -p "$LOG"
SEEN="$LOG/seen.txt"; touch "$SEEN"
last_ck=0; fails=0
while true; do
  now=$(date +%s)
  out=$(ssh -o ConnectTimeout=15 p31-ec2 "cd ~/$RUN 2>/dev/null || exit 3
    hb=\$(cat heartbeat.json 2>/dev/null); pid=\$(python3.11 -c 'import json,sys; print(json.loads(sys.argv[1])[\"pid\"])' \"\$hb\" 2>/dev/null)
    age=\$(python3.11 -c 'import json,sys,time; print(int(time.time()-json.loads(sys.argv[1])[\"ts\"]))' \"\$hb\" 2>/dev/null)
    stage=\$(python3.11 -c 'import json,sys; print(json.loads(sys.argv[1]).get(\"stage\"))' \"\$hb\" 2>/dev/null)
    if [ -n \"\$pid\" ] && kill -0 \"\$pid\" 2>/dev/null; then alive=1; else alive=0; fi
    echo HB \"\$alive\" \"\${age:-NA}\" \"\$stage\"
    cat steps.jsonl sessions.jsonl 2>/dev/null | python3.11 -c '
import json,sys
for l in sys.stdin:
    r=json.loads(l); s=r.get(\"summary\") or {}; m=s.get(\"measure\",s)
    key=(\"S\"+str(r[\"index\"])) if \"index\" in r else (\"T\"+r[\"workload\"]+str(r[\"step\"]))
    o=(r.get(\"other_traffic_before\") or {}).get(\"other_invocations\")
    print(\"R\",key,r.get(\"status\"),r.get(\"condition\",r.get(\"workload\")),r.get(\"rate\",\"\"),\"att=%s 429=%s other=%s\"%(m.get(\"slo_attainment\"),m.get(\"n_429\"),o))
'" 2>&1)
  rc=$?
  if [ $rc -ne 0 ] || ! echo "$out" | grep -q '^HB '; then
    fails=$((fails+1)); [ $fails -ge 3 ] && echo "$(date -u +%FT%TZ) ALERT ssh/host problem x$fails: $(echo "$out" | tail -1)"
    sleep "$INT"; continue
  fi
  fails=0
  read -r _ alive age stage <<<"$(echo "$out" | grep '^HB ')"
  if [ "$alive" != 1 ]; then echo "$(date -u +%FT%TZ) ALERT runner not alive (stage=$stage, heartbeat age=${age}s)"
  elif [ "$age" != NA ] && [ "$age" -gt 120 ]; then echo "$(date -u +%FT%TZ) ALERT heartbeat stale ${age}s (stage=$stage)"; fi
  echo "$out" | grep '^R ' | while read -r _ key rest; do
    grep -qx "$key" "$SEEN" || { echo "$key" >> "$SEEN"; echo "$(date -u +%FT%TZ) $key $rest"; }
  done
  if [ $((now - last_ck)) -ge "$CK" ]; then
    rsync -a "p31-ec2:$RUN" "$HERE/experiments/runs/" && echo "$(date -u +%FT%TZ) checkpoint ok" >> "$LOG/checkpoint.log" \
      || echo "$(date -u +%FT%TZ) ALERT checkpoint rsync failed"
    last_ck=$now
  fi
  sleep "$INT"
done
