"""Real-Bedrock path: preflight, command plan, and guarded execution.

Nothing in this module calls AWS unless the caller passes execute=True.
The CLI exposes that only through an explicit --execute flag.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from slc import policies as pol
from slc.paths import CONFIG_DIR, LOADGEN_DIR, REPO_ROOT, RUNS_DIR
from slc.workloads import Workload, load_workload

import yaml

PREFLIGHT_FILE = RUNS_DIR / "aws" / "preflight.json"
DAILY_QUOTA_MARKER = "too many tokens per day"
SMOKE_PROMPT = '[{"role": "user", "content": [{"text": "Say hello in one short sentence."}]}]'


class QuotaBlocked(SystemExit):
    """Daily token quota hit. Never retried."""


def aws_config() -> dict:
    return yaml.safe_load((CONFIG_DIR / "aws.yaml").read_text(encoding="utf-8"))


def check_target(cfg: dict) -> None:
    region, model = cfg["bedrock_region"], cfg["model_id"]
    if region != "us-east-2":
        raise SystemExit(f"bedrock_region must be us-east-2 for this study, got {region}")
    if not model.startswith("us."):
        raise SystemExit(
            f"model_id {model!r} is not a US cross-region inference profile; "
            "use us.amazon.nova-micro-v1:0, never amazon.nova-micro-v1:0 on demand in us-east-2"
        )


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
def preflight_commands(cfg: dict) -> list[tuple[str, list[str]]]:
    region, model = cfg["bedrock_region"], cfg["model_id"]
    q = cfg["quota_codes"]
    cmds = [
        ("identity", ["aws", "sts", "get-caller-identity", "--output", "json"]),
        (
            "inference_profile",
            [
                "aws", "bedrock", "get-inference-profile",
                "--region", region,
                "--inference-profile-identifier", model,
                "--output", "json",
            ],
        ),
        (
            "smoke_converse",
            [
                "aws", "bedrock-runtime", "converse",
                "--region", region,
                "--model-id", model,
                "--messages", SMOKE_PROMPT,
                "--output", "json",
            ],
        ),
    ]
    for label, code in q.items():
        cmds.append(
            (
                f"quota_{label}",
                [
                    "aws", "service-quotas", "get-service-quota",
                    "--service-code", "bedrock",
                    "--quota-code", code,
                    "--region", region,
                    "--output", "json",
                ],
            )
        )
    return cmds


def classify_error(stderr: str) -> str:
    text = (stderr or "").lower()
    if DAILY_QUOTA_MARKER in text:
        return "quota_blocked"
    if "throttlingexception" in text or "too many requests" in text:
        return "throttled"
    if "accessdenied" in text or "not authorized" in text:
        return "access_denied"
    if "validationexception" in text or "resourcenotfound" in text:
        return "invalid_model_or_region"
    if "unable to locate credentials" in text or "expiredtoken" in text:
        return "no_credentials"
    return "error"


@dataclass
class PreflightResult:
    status: str  # ok | quota_blocked | failed
    checked_at: str
    region: str
    model_id: str
    steps: dict = field(default_factory=dict)


def run_preflight(*, execute: bool, runner=subprocess.run, out: Path | None = None) -> PreflightResult:
    out = out or PREFLIGHT_FILE
    cfg = aws_config()
    check_target(cfg)
    cmds = preflight_commands(cfg)
    if not execute:
        print("# Preflight (not executed; pass --execute to run). Each is a single small call.")
        for label, argv in cmds:
            print(f"# {label}\n{shlex.join(argv)}")
        return PreflightResult("not_run", "", cfg["bedrock_region"], cfg["model_id"])

    result = PreflightResult("ok", datetime.now(timezone.utc).isoformat(), cfg["bedrock_region"], cfg["model_id"])
    for label, argv in cmds:
        proc = runner(argv, capture_output=True, text=True, timeout=60)
        step = {"argv": argv, "returncode": proc.returncode}
        if proc.returncode == 0:
            try:
                step["output"] = json.loads(proc.stdout or "{}")
            except json.JSONDecodeError:
                step["output"] = (proc.stdout or "")[:500]
        else:
            step["error_class"] = classify_error(proc.stderr)
            step["stderr"] = (proc.stderr or "")[:800]
        result.steps[label] = step
        if label == "smoke_converse" and proc.returncode != 0:
            # One attempt only. A daily-quota error is never retried.
            result.status = "quota_blocked" if step["error_class"] == "quota_blocked" else "failed"
            break
        if label in {"identity", "inference_profile"} and proc.returncode != 0:
            result.status = "failed"
            break
    if result.status == "ok":
        profile = result.steps.get("inference_profile", {}).get("output", {})
        if profile and profile.get("inferenceProfileId") not in (None, cfg["model_id"]):
            result.status = "failed"
            result.steps["inference_profile"]["error_class"] = "profile_id_mismatch"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result.__dict__, indent=2, default=str), encoding="utf-8")
    if result.status == "quota_blocked":
        raise QuotaBlocked(
            "Bedrock returned 'Too many tokens per day'. Environment recorded as quota-blocked in "
            f"{out}. Stop AWS experiments; do not retry. See bedrock-runtime README §Troubleshooting."
        )
    return result


def require_fresh_preflight(cfg: dict, path: Path | None = None) -> dict:
    path = path or PREFLIGHT_FILE
    if not path.exists():
        raise SystemExit(f"no preflight record at {path}; run `python -m slc aws-preflight --execute` first")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("status") != "ok":
        raise SystemExit(f"last preflight status is {doc.get('status')!r}; refusing to run")
    if doc.get("region") != cfg["bedrock_region"] or doc.get("model_id") != cfg["model_id"]:
        raise SystemExit("preflight region/model differ from configs/aws.yaml; rerun preflight")
    checked = datetime.fromisoformat(doc["checked_at"])
    age_h = (datetime.now(timezone.utc) - checked).total_seconds() / 3600
    if age_h > float(cfg["guardrails"]["preflight_max_age_h"]):
        raise SystemExit(f"preflight is {age_h:.1f} h old; rerun it")
    return doc


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------
def estimate_tokens(workload: Workload) -> dict:
    gateway = workload.estimated_gateway_tokens()
    background = sum(b.sim_tpm * (b.end_s - b.start_s) / 60.0 for b in workload.background)
    return {
        "gateway_offered_tokens": int(gateway),
        "background_tokens_upper": int(background),
        "total_upper": int(gateway + background),
        "note": "gateway figure is offered demand (upper bound on forwarded tokens); "
        "background uses the simulator's sim_tpm as an order-of-magnitude stand-in",
    }


def run_id_for(campaign: str, workload: str, policy: str, seed: int) -> str:
    return f"slc-{campaign}-{workload}-{policy}-seed{seed}".replace("_", "-")


def deploy_argv(cfg: dict, spec: pol.PolicySpec, run_id: str, policy_seed: int) -> list[str]:
    argv = [
        "terraform", f"-chdir={REPO_ROOT / cfg['terraform_dir']}", "apply", "-input=false", "-auto-approve",
        f"-var=admission_policy={spec.gateway_policy}",
        f"-var=platform_tpm_budget={spec.platform_tpm_budget}",
        f"-var=run_id={run_id}",
        f"-var=bedrock_region={cfg['bedrock_region']}",
        f"-var=bandit_seed={policy_seed}",
    ]
    if spec.controller == "rule_based":
        argv += [f"-var=adaptive_alpha={spec.alpha}", f"-var=adaptive_beta={spec.beta}", "-var=adaptive_window_s=15"]
    return argv


def wait_argv(cfg: dict) -> list[str]:
    return [
        "aws", "ecs", "wait", "services-stable",
        "--cluster", cfg["ecs_cluster"], "--services", cfg["ecs_service"],
        "--region", cfg["gateway_region"],
    ]


def background_argvs(cfg: dict, workload: Workload, out_dir: Path) -> list[list[str]]:
    argvs = []
    for i, b in enumerate(workload.background):
        argvs.append(
            [
                sys.executable, str(LOADGEN_DIR / "bedrock_background.py"),
                "--concurrency", str(b.concurrency),
                "--start-s", str(b.start_s), "--end-s", str(b.end_s),
                "--run-s", str(workload.duration_s),
                "--model", cfg["model_id"],
                "--region", cfg["bedrock_region"],
                "--prompt-class", b.prompt_class,
                "--max-tokens", str(b.max_tokens),
                "--out", str(out_dir / f"background_{i}.jsonl"),
            ]
        )
    return argvs


def locust_argv(workload: Workload, exp_file: Path) -> list[str]:
    users = len(workload.profiles)
    return [
        sys.executable, "-m", "locust", "-f", str(LOADGEN_DIR / "locustfile.py"), "--headless",
        "--host", "$GATEWAY_URL", "--users", str(users), "--spawn-rate", str(min(users, 20)),
        "--run-time", f"{int(workload.duration_s)}s", "--only-summary",
    ]


def plan(workload_names: list[str], policy_names: list[str], seeds: list[int], *, campaign: str) -> list[dict]:
    cfg = aws_config()
    check_target(cfg)
    steps = []
    for wl_name in workload_names:
        for p_name in policy_names:
            spec = pol.load_policy(p_name)
            for seed in seeds:
                wl = load_workload(wl_name, seed=seed)
                psec = 10_000 + seed
                rid = run_id_for(campaign, wl.name, spec.name, seed)
                dest = RUNS_DIR / "aws" / campaign / wl.name / spec.name / f"seed_{seed}"
                exp_file = dest / "locust_scenario.json"
                steps.append(
                    {
                        "run_id": rid,
                        "workload": wl.name,
                        "policy": spec.name,
                        "seed": seed,
                        "tokens": estimate_tokens(wl),
                        "deploy": deploy_argv(cfg, spec, rid, psec),
                        "wait": wait_argv(cfg),
                        "reset": (
                            f"SigV4 POST $GATEWAY_URL/v1/admin/reset-adaptive "
                            f"(expect adaptive_capacity={spec.platform_tpm_budget}"
                            + (", warm_state from simulator training" if spec.warm_start else "")
                            + ")"
                        )
                        if spec.reset_adaptive
                        else None,
                        "health": (
                            "SigV4 GET $GATEWAY_URL/health "
                            f"(expect policy={spec.gateway_policy}, bedrock_region={cfg['bedrock_region']}, "
                            f"experiment_model_id={cfg['model_id']})"
                        ),
                        "background": background_argvs(cfg, wl, dest),
                        "locust_env": {
                            "EXPERIMENT_FILE": str(exp_file),
                            "RUN_ID": rid,
                            "AWS_REGION": cfg["gateway_region"],
                            "LOADGEN_ROLE_ARN": "$(terraform output -json sample_role_arns | jq -r '.\"app-002\"')",
                        },
                        "locust": locust_argv(wl, exp_file),
                        "fetch": [
                            "aws", "s3", "sync", f"s3://$RESULTS_BUCKET/results/{rid}", str(dest / "raw"),
                            "--region", cfg["gateway_region"], "--only-show-errors",
                        ],
                        "summarize": f"slc.aws.summarize_aws_run -> {dest}/summary.json",
                    }
                )
    return steps


def print_plan(steps: list[dict]) -> None:
    total = sum(s["tokens"]["total_upper"] for s in steps)
    print(f"# {len(steps)} run(s); estimated upper bound {total:,} tokens. NOT executed.")
    for s in steps:
        print(f"\n## {s['run_id']}  (~{s['tokens']['total_upper']:,} tokens)")
        print(shlex.join(s["deploy"]))
        print(shlex.join(s["wait"]))
        if s["reset"]:
            print(f"# {s['reset']}")
        print(f"# {s['health']}")
        for bg in s["background"]:
            print(shlex.join(bg) + " &")
        env = " ".join(f"{k}={v}" for k, v in s["locust_env"].items())
        print(f"(cd loadgen && {env} {shlex.join(s['locust'])})")
        print(shlex.join(s["fetch"]))
        print(f"# {s['summarize']}")


# ---------------------------------------------------------------------------
# Guarded execution
# ---------------------------------------------------------------------------
def execute_plan(steps: list[dict], *, campaign: str) -> None:  # pragma: no cover - touches AWS
    """Run the planned steps for real. Every guard runs before the first call."""
    cfg = aws_config()
    check_target(cfg)
    require_fresh_preflight(cfg)
    g = cfg["guardrails"]
    per_run = max(s["tokens"]["total_upper"] for s in steps)
    total = sum(s["tokens"]["total_upper"] for s in steps)
    if per_run > g["max_tokens_per_run"]:
        raise SystemExit(f"a run estimates {per_run:,} tokens > max_tokens_per_run {g['max_tokens_per_run']:,}")
    if total > g["max_tokens_per_invocation"]:
        raise SystemExit(f"invocation estimates {total:,} tokens > max_tokens_per_invocation")
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import run_experiment as rx  # shared helpers: terraform outputs, SigV4 calls

    gateway = rx._tf_output("api_endpoint")
    bucket = rx._tf_output("results_bucket")
    role = json.loads(
        subprocess.check_output(
            ["terraform", f"-chdir={REPO_ROOT / cfg['terraform_dir']}", "output", "-json", "sample_role_arns"],
            text=True,
        )
    )["app-002"]
    for s in steps:
        dest = RUNS_DIR / "aws" / campaign / s["workload"] / s["policy"] / f"seed_{s['seed']}"
        if (dest / "summary.json").exists():
            raise SystemExit(f"{dest} already has results; use a new --campaign instead of overwriting")
        dest.mkdir(parents=True, exist_ok=True)
        spec = pol.load_policy(s["policy"])
        wl = load_workload(s["workload"], seed=s["seed"])
        subprocess.check_call(s["deploy"])
        subprocess.check_call(s["wait"])
        health = rx._signed_json("GET", f"{gateway.rstrip('/')}/health", role)
        if health.get("bedrock_region") != cfg["bedrock_region"] or health.get("experiment_model_id") != cfg["model_id"]:
            raise SystemExit(f"gateway /health reports {health}; expected {cfg['bedrock_region']} / {cfg['model_id']}")
        if spec.reset_adaptive:
            body = {}
            if spec.warm_start:
                warm = RUNS_DIR / "sim" / campaign / "_warm" / f"{spec.name}.json"
                if not warm.exists():
                    raise SystemExit(f"warm state {warm} missing; train it with `python -m slc sim` first")
                body["warm_state"] = json.loads(warm.read_text(encoding="utf-8"))["state"]
            payload = rx._signed_json(
                "POST", f"{gateway.rstrip('/')}/v1/admin/reset-adaptive", role, body=json.dumps(body)
            )
            if int(payload.get("adaptive_capacity", -1)) != spec.platform_tpm_budget:
                raise SystemExit(f"reset returned {payload}")
        exp = wl.to_locust_scenario(s["run_id"])
        (dest / "locust_scenario.json").write_text(json.dumps(exp), encoding="utf-8")
        procs = [subprocess.Popen(argv, cwd=str(LOADGEN_DIR)) for argv in s["background"]]
        t0 = time.time()
        env = {
            **__import__("os").environ,
            "GATEWAY_URL": gateway,
            "LOADGEN_ROLE_ARN": role,
            "EXPERIMENT_FILE": str(dest / "locust_scenario.json"),
            "RUN_ID": s["run_id"],
            "AWS_REGION": cfg["gateway_region"],
        }
        argv = [a if a != "$GATEWAY_URL" else gateway for a in s["locust"]]
        try:
            subprocess.call(argv, env=env, cwd=str(LOADGEN_DIR))
        finally:
            for p in procs:
                p.terminate()
        fetch = [a.replace("$RESULTS_BUCKET", bucket) for a in s["fetch"]]
        subprocess.call(fetch)
        (dest / "run_start.json").write_text(json.dumps({"t0_epoch": t0}), encoding="utf-8")
        summarize_aws_run(dest, wl, spec, seed=s["seed"], campaign=campaign, run_id=s["run_id"], t0=t0, health=health)


def summarize_aws_run(dest: Path, wl: Workload, spec: pol.PolicySpec, *, seed: int, campaign: str, run_id: str, t0: float, health: dict) -> dict:
    """Split raw S3 JSONL into requests/controller logs and compute metrics."""
    from slc.metadata import build_metadata
    from slc.metrics import run_metrics
    from slc.sim_runner import write_csv, write_jsonl

    requests, decisions = [], []
    for f in sorted((dest / "raw").rglob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            (decisions if e.get("record_type") == "controller" else requests).append(e)
    if any(e.get("daily_quota_exhausted") for e in requests):
        (dest / "QUOTA_BLOCKED").write_text("daily token quota hit during run; results invalid\n", encoding="utf-8")
        raise QuotaBlocked(f"{dest}: daily quota exhausted during run; campaign stopped")
    for d in decisions:
        d["t"] = float(d.get("ts", t0)) - t0
    decisions.sort(key=lambda d: d["t"])
    trace = [{"t": 0.0, "capacity": float(spec.platform_tpm_budget), "action": "init", "source": "init"}]
    trace += [{"t": d["t"], "capacity": float(d["capacity_after"]), "action": d.get("action"), "source": d.get("source")} for d in decisions]
    cfg = pol.controller_config()
    b = cfg["bounds"]
    summary = run_metrics(
        wl, requests, decisions, trace,
        c_min=float(b["c_min"]), c_max=float(b["c_max"]), shield=cfg["shield"], static=spec.controller == "static",
    )
    meta = build_metadata(
        run_id=run_id, mode="aws", campaign=campaign, scenario=wl.name, workload_family=wl.family,
        policy=spec.name, controller=spec.controller, gateway_policy=spec.gateway_policy,
        workload_seed=seed, policy_seed=10_000 + seed, sim_seed=None,
        aws_region=health.get("bedrock_region"), model_id=health.get("experiment_model_id"), backend="bedrock",
        workload_fingerprint=wl.fingerprint(), warm_start=spec.warm_start, duration_s=wl.duration_s,
        n_requests=len(requests), n_decisions=len(decisions),
    )
    write_jsonl(dest / "requests.jsonl", requests)
    write_jsonl(dest / "controller.jsonl", decisions)
    write_csv(dest / "capacity_trace.csv", trace)
    write_csv(dest / "phase_trace.csv", wl.phase_trace(step_s=15.0))
    (dest / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    doc = {"metadata": meta, **summary}
    (dest / "summary.json").write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    return doc
