#!/usr/bin/env bash
# P3.1 EC2 client setup (run from the Mac, papers/p3_1_workload_capacity). NOT RUN YET.
#
# Requires the owner's explicit approval to re-create the least-privilege instance role (an IAM change) and of the
# P3.1 budget. Refuses unless P31_APPROVED_IAM=1 and P31_APPROVED_BUDGET=1. Same reviewed policy as P3.0 / capacity
# phase 2; no keys on the host; dead-man STOPS the instance (EBS data survive).
set -euo pipefail
[[ "${P31_APPROVED_IAM:-}" == 1 && "${P31_APPROVED_BUDGET:-}" == 1 ]] || { echo "refused: approvals not given"; exit 2; }
export AWS_PROFILE=research-admin AWS_REGION=us-east-1
POLICY=../safe_capacity_learning/docs/research_iam_policy.json
TAG='Key=Project,Value=p3-1-workload-capacity'
MYIP=$(curl -s https://checkip.amazonaws.com)

aws iam create-role --role-name slc-capacity-ec2-client --tags $TAG \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam put-role-policy --role-name slc-capacity-ec2-client --policy-name slc-capacity-least-privilege --policy-document file://$POLICY
aws iam create-instance-profile --instance-profile-name slc-capacity-ec2-client --tags $TAG
aws iam add-role-to-instance-profile --instance-profile-name slc-capacity-ec2-client --role-name slc-capacity-ec2-client
sleep 15

aws ec2 create-key-pair --key-name p31-ec2 --key-type ed25519 --query KeyMaterial --output text > ~/.ssh/p31-ec2.pem
chmod 600 ~/.ssh/p31-ec2.pem
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
SG=$(aws ec2 create-security-group --group-name p31-ec2 --description "P3.1 client: SSH from owner IP" --vpc-id $VPC --query GroupId --output text)
aws ec2 authorize-security-group-ingress --group-id $SG --protocol tcp --port 22 --cidr $MYIP/32
AMI=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 --query Parameter.Value --output text)
IID=$(aws ec2 run-instances --image-id $AMI --instance-type c7g.xlarge --key-name p31-ec2 --security-group-ids $SG \
  --iam-instance-profile Name=slc-capacity-ec2-client --metadata-options HttpTokens=required,HttpEndpoint=enabled \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=30,VolumeType=gp3,DeleteOnTermination=true}' \
  --instance-initiated-shutdown-behavior stop \
  --tag-specifications "ResourceType=instance,Tags=[{$TAG},{Key=Name,Value=p31-client}]" "ResourceType=volume,Tags=[{$TAG}]" \
  --query 'Instances[0].InstanceId' --output text)
aws ec2 wait instance-status-ok --instance-ids $IID
IP=$(aws ec2 describe-instances --instance-ids $IID --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "instance $IID $IP"
# one SSH alias (zsh does not word-split option variables)
printf '\nHost p31-ec2\n  HostName %s\n  User ec2-user\n  IdentityFile ~/.ssh/p31-ec2.pem\n  LogLevel ERROR\n  StrictHostKeyChecking accept-new\n' "$IP" >> ~/.ssh/config

ssh p31-ec2 'sudo dnf install -y -q python3.11 python3.11-pip rsync tmux >/dev/null && python3.11 -m pip install -q --user boto3==1.36.16 numpy pyyaml pytest matplotlib && sudo shutdown -h +3120 "p31 dead-man (stop)" && mkdir -p ~/papers'
rsync -az --exclude experiments --exclude __pycache__ ../safe_capacity_learning p31-ec2:papers/
rsync -az --exclude experiments --exclude __pycache__ ../p3_temporal_variability p31-ec2:papers/
rsync -az --exclude experiments/runs --exclude experiments/plots --exclude experiments/monitor --exclude __pycache__ ./ p31-ec2:papers/p3_1_workload_capacity/
ssh p31-ec2 'cd ~/papers/p3_1_workload_capacity && mkdir -p experiments/runs && python3.11 -m pytest -q -k "not figures" && python3.11 -m p31.runner preflight'
echo "next: see docs/EXPERIMENT_PROTOCOL.md section 9 (a0, sweep day 1, sweep day 2, freeze, campaign)"
