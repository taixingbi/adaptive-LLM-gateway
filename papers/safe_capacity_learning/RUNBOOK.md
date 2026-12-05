# Runbook

All commands run from `papers/safe_capacity_learning/` with the repo venv
(`../../.venv/bin/python`, written as `PY` below). Nothing touches AWS
without `--execute`.

```bash
PY=../../.venv/bin/python
```

## 0. Setup and tests (must pass before any AWS run)

```bash
(cd ../.. && python3.11 -m venv .venv && .venv/bin/pip install -r loadgen/requirements.txt -r analysis/requirements.txt -r gateway/requirements-dev.txt)
(cd ../../gateway && ../.venv/bin/python -m pytest -q)     # controllers, shield, reward, admission
(cd ../../loadgen && ../.venv/bin/python -m pytest -q)
$PY -m pytest -q                                           # workloads, simulator, analysis, AWS guards
```

## 1. Offline dry run (no AWS)

```bash
$PY -m slc dry-run                     # all workloads × 5 arms × seeds 1-5 + static grid, then summaries, plots, AWS plan
$PY -m slc sim --workloads token_burst --policies rule_based_adaptive,safe_contextual_bandit --seeds 1-5 --campaign sim-dev
$PY -m slc summarize --mode sim --campaign sim-dev
$PY -m slc plots --mode sim --campaign sim-dev --seed 1
```

The outputs land under `experiments/{runs,summaries,plots}/sim/<campaign>/`.
They check the pipeline only.

## 2. One-time infrastructure change for this study

The gateway stack stays in **us-east-1**: API Gateway, ECS, Redis and S3.
Bedrock calls go to **us-east-2** through the new `BEDROCK_REGION`
environment variable. The gateway's IAM policy allows `bedrock:InvokeModel*`
on `*`, so no IAM change is needed.

1. Build and push the gateway image with this branch's code (`bandit-slo`,
   controller logging, `BEDROCK_REGION`):

   ```bash
   cd ../..
   ECR=$(terraform -chdir=terraform/envs/dev output -raw ecr_repository_url)
   aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin "$ECR"
   docker build --platform linux/amd64 -t "$ECR:latest" gateway && docker push "$ECR:latest"
   ```

2. Each run's `terraform apply` passes `-var=bedrock_region=us-east-2`. The
   runner does this; see the plan output.

3. The background-load script already accepts `--region`. The runner passes
   `us-east-2`.

## 3. AWS preflight

```bash
$PY -m slc aws-preflight             # prints the commands
$PY -m slc aws-preflight --execute   # runs them once, writes experiments/runs/aws/preflight.json
```

It runs these, each once:

```bash
aws sts get-caller-identity --output json
aws bedrock get-inference-profile --region us-east-2 --inference-profile-identifier us.amazon.nova-micro-v1:0 --output json
aws bedrock-runtime converse --region us-east-2 --model-id us.amazon.nova-micro-v1:0 \
  --messages '[{"role": "user", "content": [{"text": "Say hello in one short sentence."}]}]' --output json
aws service-quotas get-service-quota --service-code bedrock --quota-code L-D2912E70 --region us-east-2 --output json   # tokens/day
aws service-quotas get-service-quota --service-code bedrock --quota-code L-DC7FF66C --region us-east-2 --output json   # CRIS TPM
aws service-quotas get-service-quota --service-code bedrock --quota-code L-3F110E0F --region us-east-2 --output json   # CRIS RPM
```

**If the smoke call returns `ThrottlingException: Too many tokens per day`,**
stop. The preflight records `quota_blocked` and does not retry. Check the
applied quota against the default (bedrock-runtime README, "Troubleshooting").
An applied value of 0 needs an AWS support case.

## 4. First small smoke experiment

About 23k tokens: 2 minutes at 20 RPM with short prompts, one repetition.

```bash
$PY -m slc aws-plan --workloads aws_smoke --policies rule_based_adaptive --seeds 1 --campaign aws-smoke   # review
$PY -m slc aws-run  --workloads aws_smoke --policies rule_based_adaptive --seeds 1 --campaign aws-smoke --execute
```

Check:
- `experiments/runs/aws/aws-smoke/aws_smoke/rule_based_adaptive/seed_1/`
  holds `requests.jsonl` and `controller.jsonl`.
- `metadata.json` shows `aws_region: us-east-2`.
- `requests.jsonl` has `bedrock_region: us-east-2` on every event.

Then repeat with `--policies safe_contextual_bandit` to check the learned
controller's log and shield path on the real gateway.

## 5. Baseline re-runs in the current environment

```bash
$PY -m slc aws-plan --workloads token_burst,provider_contraction \
  --policies static_c0,static_cmax,rule_based_adaptive --seeds 1-5 --campaign aws-2026-12-baselines
```

Review the token estimate it prints, then run the same command as `aws-run`
with `--execute`. Run one workload per invocation if the estimate is close
to `max_tokens_per_invocation`.

## 6. Full matrix

```bash
for W in load_sweep token_burst noisy_neighbor provider_contraction multi_phase_nonstationary stochastic_nonstationary; do
  $PY -m slc aws-run --workloads $W \
    --policies static_c0,static_cmax,rule_based_adaptive,safe_contextual_bandit \
    --seeds 1-5 --campaign aws-2026-12-main --execute || break
done
$PY -m slc summarize --mode aws --campaign aws-2026-12-main
$PY -m slc plots --mode aws --campaign aws-2026-12-main
```

The warm arm also needs its simulator-trained state, under the same
campaign name:

```bash
$PY -m slc sim --workloads token_burst --policies safe_contextual_bandit_warm --seeds 1 --campaign aws-2026-12-main
```

This writes `experiments/runs/sim/aws-2026-12-main/_warm/…`.

## Troubleshooting

| Symptom | Action |
|---|---|
| `QuotaBlocked` | Stop for the day; record it in EXPERIMENT_PLAN §9. Do not retry. |
| `/health reports …` mismatch | The image is old or `BEDROCK_REGION` is unset. Rebuild and push, then re-apply. |
| `reset returned …` | Another task held old state. Re-run that repetition under the same campaign only if no `summary.json` was written. |
| `already has results` | Use a new `--campaign`. Results are never overwritten. |
| Gateway logs `safety-shield override` | Expected under provider pressure. Each override is also in `controller.jsonl`. |
