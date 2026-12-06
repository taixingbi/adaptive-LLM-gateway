#!/usr/bin/env bash
# P3.0 EC2 client setup (run from the Mac, papers/p3_temporal_variability). NOT RUN YET.
#
# Requires the owner's explicit approval of blocker B1 (re-create the least-privilege instance role:
# an IAM change) and of the P3.0 budget. Refuses to run unless P3_APPROVED_IAM=1 and P3_APPROVED_BUDGET=1.
set -euo pipefail
[[ "${P3_APPROVED_IAM:-}" == 1 && "${P3_APPROVED_BUDGET:-}" == 1 ]] || { echo "refused: approvals not given"; exit 2; }
export AWS_PROFILE=research-admin AWS_REGION=us-east-1
POLICY=../safe_capacity_learning/docs/research_iam_policy.json
TAG='Key=Project,Value=p3-temporal-variability'
MYIP=$(curl -s https://checkip.amazonaws.com)

# 1. least-privilege instance role (same reviewed policy as capacity phase 2; Nova Micro invoke + read-only checks)
aws iam create-role --role-name slc-capacity-ec2-client --tags $TAG \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam put-role-policy --role-name slc-capacity-ec2-client --policy-name slc-capacity-least-privilege --policy-document file://$POLICY
aws iam create-instance-profile --instance-profile-name slc-capacity-ec2-client --tags $TAG
aws iam add-role-to-instance-profile --instance-profile-name slc-capacity-ec2-client --role-name slc-capacity-ec2-client
sleep 15

# 2. key, security group (SSH from the owner's IP only), instance (dead-man STOPS, so EBS data survive)
aws ec2 create-key-pair --key-name p3-ec2 --key-type ed25519 --query KeyMaterial --output text > ~/.ssh/p3-ec2.pem
chmod 600 ~/.ssh/p3-ec2.pem
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
SG=$(aws ec2 create-security-group --group-name p3-ec2 --description "P3 client: SSH from owner IP" --vpc-id $VPC --query GroupId --output text)
aws ec2 authorize-security-group-ingress --group-id $SG --protocol tcp --port 22 --cidr $MYIP/32
AMI=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 --query Parameter.Value --output text)
IID=$(aws ec2 run-instances --image-id $AMI --instance-type c7g.medium --key-name p3-ec2 --security-group-ids $SG \
  --iam-instance-profile Name=slc-capacity-ec2-client --metadata-options HttpTokens=required,HttpEndpoint=enabled \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=20,VolumeType=gp3,DeleteOnTermination=true}' \
  --instance-initiated-shutdown-behavior stop \
  --tag-specifications "ResourceType=instance,Tags=[{$TAG},{Key=Name,Value=p3-client}]" "ResourceType=volume,Tags=[{$TAG}]" \
  --query 'Instances[0].InstanceId' --output text)
aws ec2 wait instance-status-ok --instance-ids $IID
IP=$(aws ec2 describe-instances --instance-ids $IID --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "instance $IID $IP"

# 3. software: Python 3.11, boto3 1.36.16 (same as the validated client), numpy, pyyaml; dead-man shutdown at 27 h
S="ssh -i $HOME/.ssh/p3-ec2.pem -o StrictHostKeyChecking=accept-new ec2-user@$IP"
$S 'sudo dnf install -y -q python3.11 python3.11-pip rsync tmux >/dev/null && python3.11 -m pip install -q --user boto3==1.36.16 numpy pyyaml pytest && sudo shutdown -h +1620 "p3 dead-man (stop)"'
$S 'mkdir -p ~/papers'
rsync -az -e "ssh -i $HOME/.ssh/p3-ec2.pem" --exclude experiments --exclude __pycache__ ../safe_capacity_learning ec2-user@$IP:papers/
rsync -az -e "ssh -i $HOME/.ssh/p3-ec2.pem" --exclude experiments/runs --exclude experiments/plots --exclude __pycache__ ./ ec2-user@$IP:papers/p3_temporal_variability/
$S 'cd ~/papers/p3_temporal_variability && mkdir -p experiments/runs && python3.11 -m pytest -q -k "not figures" && python3.11 -m p3.runner preflight'
echo "next (after preflight ok): calibrate, then campaign in tmux; see docs/EXPERIMENT_PROTOCOL.md §8"
