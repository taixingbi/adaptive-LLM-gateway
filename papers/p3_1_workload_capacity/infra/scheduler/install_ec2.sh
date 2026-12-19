#!/usr/bin/env bash
# Install the P3.1 launcher on the EC2 client and verify it WITHOUT Bedrock calls. Run from papers/p3_1_workload_capacity
# after deploy.sh. Starts the stopped instance (EC2 time only), syncs the current code, copies reschedule.json,
# installs the systemd units, runs the launcher in dry-run mode (integrity, ledger fix on a temp copy, tests, read-only
# preflight), uploads the initial checkpoint, reboots once to prove an unauthorized boot stays idle, then stops.
set -euo pipefail
export AWS_PROFILE=research-admin AWS_REGION=us-east-1 AWS_PAGER=""
I=i-0e155e8538d1ef914; B=p31-campaign-751605536513-use1
st=$(aws ec2 describe-instances --instance-ids $I --query 'Reservations[0].Instances[0].State.Name' --output text)
[[ "$st" == stopped || "$st" == running ]] || { echo "instance state $st"; exit 2; }
aws s3api head-object --bucket $B --key control/launch.lock >/dev/null 2>&1 && { echo "launch lock exists: refusing"; exit 2; }
aws ec2 start-instances --instance-ids $I >/dev/null; aws ec2 wait instance-status-ok --instance-ids $I
IP=$(aws ec2 describe-instances --instance-ids $I --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
python3 - "$IP" <<'EOF'
import re, sys, pathlib
p = pathlib.Path.home() / ".ssh/config"; s = p.read_text()
s = re.sub(r"(Host p31-ec2\n\s+HostName )\S+", r"\g<1>" + sys.argv[1], s); p.write_text(s)
EOF
until ssh -o ConnectTimeout=5 p31-ec2 true 2>/dev/null; do sleep 5; done
ssh p31-ec2 'sudo shutdown -c 2>/dev/null; sudo shutdown -h +90 "p31 install dead-man"; systemctl is-active p31-campaign.service || true; pgrep -af p31.runner || echo "no runner"'
rsync -az --exclude experiments/runs --exclude experiments/plots --exclude experiments/monitor --exclude __pycache__ ./ p31-ec2:papers/p3_1_workload_capacity/
rsync -az --exclude experiments --exclude __pycache__ ../p3_temporal_variability ../safe_capacity_learning p31-ec2:papers/
scp -q experiments/runs/p3_1/reschedule.json p31-ec2:papers/p3_1_workload_capacity/experiments/runs/p3_1/reschedule.json
ssh p31-ec2 'mkdir -p ~/p31-ops && cp ~/papers/p3_1_workload_capacity/infra/scheduler/ec2/*.sh ~/p31-ops/ && chmod +x ~/p31-ops/*.sh \
  && sudo cp ~/papers/p3_1_workload_capacity/infra/scheduler/ec2/p31-*.{service,timer} /etc/systemd/system/ \
  && sudo systemctl daemon-reload && sudo systemctl enable p31-campaign.service p31-sync.timer && aws --version'
echo "--- EBS vs Mac checksums (run state)"
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity/experiments/runs/p3_1 && sha256sum ledger.json sessions.jsonl reschedule.json frozen_design.json'
(cd experiments/runs/p3_1 && shasum -a 256 ledger.json sessions.jsonl reschedule.json frozen_design.json)
echo "--- launcher dry run (no Bedrock)"
ssh p31-ec2 'P31_LAUNCH_DRY=1 ~/p31-ops/p31_campaign.sh; echo "exit $?"'
echo "--- initial checkpoint to S3"
ssh p31-ec2 'P31_FORCE_SYNC=1 ~/p31-ops/p31_sync.sh && aws s3 ls s3://'$B'/runs/p3_1/ --summarize | tail -2'
echo "--- reboot: unauthorized boot must stay idle"
ssh p31-ec2 'sudo reboot' || true
sleep 60; until ssh -o ConnectTimeout=5 p31-ec2 true 2>/dev/null; do sleep 5; done; sleep 75
ssh p31-ec2 'systemctl status p31-campaign.service --no-pager | head -5; tail -3 ~/papers/p3_1_workload_capacity/experiments/runs/p3_1/launcher.log; pgrep -af p31.runner || echo "no runner"; systemctl list-timers p31-sync.timer --no-pager | head -3'
aws s3 cp s3://$B/status/ec2_status.json -
echo "--- stop"
aws ec2 stop-instances --instance-ids $I >/dev/null; aws ec2 wait instance-stopped --instance-ids $I; echo stopped
