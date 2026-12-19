#!/usr/bin/env bash
# Remove the temporary P3.1 scheduling resources after the campaign (run from papers/p3_1_workload_capacity).
#   infra/scheduler/teardown.sh scheduling   # schedule (if still there), Lambda, its log group, both new roles, EC2 ops policy
#   infra/scheduler/teardown.sh bucket       # S3 bucket incl. all versions -- only after the Mac copy is verified
# The instance, its role and the other P3.1 resources are removed by the P3.1 teardown, not here.
set -euo pipefail
export AWS_PROFILE=research-admin AWS_REGION=us-east-1 AWS_PAGER=""
B=p31-campaign-751605536513-use1
case "${1:-}" in
scheduling)
  aws scheduler delete-schedule --name p31-a4-launch 2>/dev/null || echo "schedule already deleted"
  aws lambda delete-function --function-name p31-launch-gate || true
  aws logs delete-log-group --log-group-name /aws/lambda/p31-launch-gate || true
  aws iam delete-role-policy --role-name p31-launch-gate --policy-name p31-launch-gate || true
  aws iam delete-role --role-name p31-launch-gate || true
  aws iam delete-role-policy --role-name p31-scheduler-invoke --policy-name p31-invoke-gate || true
  aws iam delete-role --role-name p31-scheduler-invoke || true
  aws iam delete-role-policy --role-name slc-capacity-ec2-client --policy-name p31-campaign-ops || true ;;
bucket)
  [[ "${P31_MAC_COPY_VERIFIED:-}" == 1 ]] || { echo "refused: verify the Mac copy first (P31_MAC_COPY_VERIFIED=1)"; exit 2; }
  python3 - "$B" <<'EOF'
import boto3, sys
b = boto3.session.Session(profile_name="research-admin", region_name="us-east-1").resource("s3").Bucket(sys.argv[1])
b.object_versions.delete(); b.delete(); print("bucket deleted")
EOF
  ;;
*) echo "usage: $0 scheduling|bucket"; exit 2 ;;
esac
