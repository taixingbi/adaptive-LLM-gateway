#!/usr/bin/env bash
# P3.1 A4 serverless launch: EventBridge Scheduler (one-time, Mon 2026-12-21 03:05 America/New_York) -> Lambda launch
# gate -> EC2 StartInstances -> systemd p31-campaign.service. Run from papers/p3_1_workload_capacity on the Mac.
#
# Creates IAM (roles p31-launch-gate, p31-scheduler-invoke; inline policy p31-campaign-ops on slc-capacity-ec2-client)
# and refuses unless the owner approved those IAM changes: P31_APPROVED_SCHED_IAM=1. Idempotent where AWS allows.
# Never calls Bedrock. Ends with a dry-run invocation of the gate (no lock, no start).
set -euo pipefail
[[ "${P31_APPROVED_SCHED_IAM:-}" == 1 ]] || { echo "refused: IAM changes not approved (P31_APPROVED_SCHED_IAM=1)"; exit 2; }
export AWS_PROFILE=research-admin AWS_REGION=us-east-1 AWS_PAGER=""
A=751605536513; B=p31-campaign-751605536513-use1; FN=p31-launch-gate
H=infra/scheduler; RUNS=experiments/runs/p3_1
TAGS='Key=Project,Value=p3-1-workload-capacity'
[[ "$(aws sts get-caller-identity --query Account --output text)" == "$A" ]] || { echo "wrong account"; exit 2; }

# --- S3: private, encrypted, versioned, TLS-only -----------------------------------------------------------------
aws s3api head-bucket --bucket $B 2>/dev/null || aws s3api create-bucket --bucket $B
aws s3api put-public-access-block --bucket $B --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket $B --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-versioning --bucket $B --versioning-configuration Status=Enabled
aws s3api put-bucket-tagging --bucket $B --tagging 'TagSet=[{Key=Project,Value=p3-1-workload-capacity}]'
aws s3api put-bucket-lifecycle-configuration --bucket $B --lifecycle-configuration \
  '{"Rules":[{"ID":"noncurrent-30d","Status":"Enabled","Filter":{},"NoncurrentVersionExpiration":{"NoncurrentDays":30}}]}'
aws s3api put-bucket-policy --bucket $B --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"TLSOnly\",\"Effect\":\"Deny\",\"Principal\":\"*\",\"Action\":\"s3:*\",\"Resource\":[\"arn:aws:s3:::$B\",\"arn:aws:s3:::$B/*\"],\"Condition\":{\"Bool\":{\"aws:SecureTransport\":\"false\"}}}]}"

# --- gate inputs (byte copies of the frozen run state + plan/approval) ----------------------------------------
for f in ledger.json sessions.jsonl reschedule.json; do aws s3 cp $RUNS/$f s3://$B/state/$f --only-show-errors; done
aws s3 cp $H/state/launch_plan.json s3://$B/state/launch_plan.json --only-show-errors
aws s3 cp $H/state/approval.json s3://$B/control/approval.json --only-show-errors

# --- IAM (approved) -------------------------------------------------------------------------------------------
aws iam get-role --role-name $FN >/dev/null 2>&1 || aws iam create-role --role-name $FN --tags $TAGS \
  --assume-role-policy-document file://$H/iam/lambda_trust.json >/dev/null
aws iam put-role-policy --role-name $FN --policy-name p31-launch-gate --policy-document file://$H/iam/lambda_policy.json
aws iam get-role --role-name p31-scheduler-invoke >/dev/null 2>&1 || aws iam create-role --role-name p31-scheduler-invoke --tags $TAGS \
  --assume-role-policy-document file://$H/iam/scheduler_trust.json >/dev/null
aws iam put-role-policy --role-name p31-scheduler-invoke --policy-name p31-invoke-gate --policy-document file://$H/iam/scheduler_policy.json
aws iam put-role-policy --role-name slc-capacity-ec2-client --policy-name p31-campaign-ops --policy-document file://$H/iam/ec2_ops_policy.json
sleep 15   # IAM propagation

# --- Lambda ---------------------------------------------------------------------------------------------------
aws logs create-log-group --log-group-name /aws/lambda/$FN --tags Project=p3-1-workload-capacity 2>/dev/null || true
aws logs put-retention-policy --log-group-name /aws/lambda/$FN --retention-in-days 30
Z=$(mktemp -d)/gate.zip; (cd $H && zip -q -j "$Z" launch_gate.py)
if aws lambda get-function --function-name $FN >/dev/null 2>&1; then
  aws lambda update-function-code --function-name $FN --zip-file fileb://$Z >/dev/null
else
  for i in 1 2 3 4 5; do
    aws lambda create-function --function-name $FN --runtime python3.12 --architectures arm64 --handler launch_gate.handler \
      --role arn:aws:iam::$A:role/$FN --zip-file fileb://$Z --timeout 90 --memory-size 256 \
      --environment "Variables={P31_BUCKET=$B,P31_INSTANCE=i-0e155e8538d1ef914}" --tags Project=p3-1-workload-capacity >/dev/null && break
    sleep 10   # role not yet assumable
  done
fi
aws lambda wait function-active-v2 --function-name $FN
aws lambda put-function-event-invoke-config --function-name $FN --maximum-retry-attempts 0 >/dev/null

# --- one-time schedule (deleted by Scheduler after it fires) ----------------------------------------------------
TARGET="{\"Arn\":\"arn:aws:lambda:us-east-1:$A:function:$FN\",\"RoleArn\":\"arn:aws:iam::$A:role/p31-scheduler-invoke\",\"Input\":\"{}\",\"RetryPolicy\":{\"MaximumRetryAttempts\":3,\"MaximumEventAgeInSeconds\":1800}}"
aws scheduler get-schedule --name p31-a4-launch >/dev/null 2>&1 && aws scheduler delete-schedule --name p31-a4-launch
aws scheduler create-schedule --name p31-a4-launch --description "P3.1 A4 one-time launch gate" \
  --schedule-expression "at(2026-12-21T03:05:00)" --schedule-expression-timezone America/New_York \
  --flexible-time-window Mode=OFF --action-after-completion DELETE --state ENABLED --target "$TARGET" >/dev/null

# --- verification without Bedrock: dry-run gate -----------------------------------------------------------------
O=$(mktemp)
aws lambda invoke --function-name $FN --payload '{"dry_run": true}' --cli-binary-format raw-in-base64-out "$O" >/dev/null
python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); print(json.dumps({k:r.get(k) for k in ("passed","gates","budget_projection","observed","action")}, indent=1))' "$O"
aws scheduler get-schedule --name p31-a4-launch --query '{expr:ScheduleExpression,tz:ScheduleExpressionTimezone,state:State,after:ActionAfterCompletion,target:Target.Arn}'
