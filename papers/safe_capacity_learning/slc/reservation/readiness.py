"""E0 — AWS readiness. Prints commands unless execute=True.

Each step is one small, read-only call except `converse_smoke` and
`stream_smoke`, which each make ONE tiny Bedrock call (maxTokens 16).
A "Too many tokens per day" answer stops E0 at once, with no retry.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from slc.paths import RUNS_DIR
from slc.reservation.client import DAILY_QUOTA_MARKER

READINESS_FILE = RUNS_DIR / "reservation" / "e0_readiness.json"


class QuotaBlocked(SystemExit):
    pass


def e0_commands(region: str, model_id: str) -> list[tuple[str, list[str]]]:
    return [
        ("identity", ["aws", "sts", "get-caller-identity", "--output", "json"]),
        ("inference_profile", ["aws", "bedrock", "get-inference-profile", "--region", region,
                               "--inference-profile-identifier", model_id, "--output", "json"]),
        ("quotas_nova_micro", ["aws", "service-quotas", "list-service-quotas", "--service-code", "bedrock",
                               "--region", region, "--query", "Quotas[?contains(QuotaName, 'Nova Micro')]", "--output", "json"]),
        ("quotas_per_day", ["aws", "service-quotas", "list-service-quotas", "--service-code", "bedrock",
                            "--region", region, "--query", "Quotas[?contains(QuotaName, 'per day') || contains(QuotaName, 'Per Day')]", "--output", "json"]),
        ("converse_smoke", ["aws", "bedrock-runtime", "converse", "--region", region, "--model-id", model_id,
                            "--messages", '[{"role": "user", "content": [{"text": "Say hello in one short sentence."}]}]',
                            "--inference-config", '{"maxTokens": 16}', "--output", "json"]),
        # The AWS CLI does not support event-stream operations, so streaming is checked with boto3.
        ("stream_smoke", [sys.executable, "-m", "slc.reservation", "stream-smoke", "--execute"]),
        ("cloudwatch_metrics", ["aws", "cloudwatch", "list-metrics", "--namespace", "AWS/Bedrock", "--region", region, "--output", "json"]),
        ("pricing", ["aws", "pricing", "get-products", "--service-code", "AmazonBedrock", "--region", "us-east-1",
                     "--filters", f"Type=TERM_MATCH,Field=regionCode,Value={region}", "--max-items", "400", "--output", "json"]),
    ]


def parse_quotas(rows: list[dict]) -> dict:
    """Pick the cross-region TPM/RPM and per-day quotas out of Service Quotas rows."""
    out: dict = {}
    for q in rows or []:
        name = q.get("QuotaName", "")
        low = name.lower()
        val = q.get("Value")
        entry = {"name": name, "code": q.get("QuotaCode"), "value": val, "adjustable": q.get("Adjustable")}
        if "cross-region" in low and "tokens per minute" in low:
            out["cris_tpm"] = entry
        elif "cross-region" in low and "requests per minute" in low:
            out["cris_rpm"] = entry
        elif "tokens per day" in low or "max tokens per day" in low:
            out.setdefault("tokens_per_day", entry)
        elif "on-demand" in low and "tokens per minute" in low:
            out["on_demand_tpm"] = entry
        elif "requests per minute" in low:
            out.setdefault("on_demand_rpm", entry)
    return out


def cloudwatch_dimensions(list_metrics_output: dict, model_id: str) -> dict:
    base = model_id.split(".", 1)[1]
    seen: dict[str, set] = {}
    for m in list_metrics_output.get("Metrics", []):
        for d in m.get("Dimensions", []):
            if d.get("Name") == "ModelId" and d.get("Value") in (model_id, base):
                seen.setdefault(d["Value"], set()).add(m["MetricName"])
    return {k: sorted(v) for k, v in seen.items()}


def run_e0(region: str, model_id: str, *, execute: bool, runner=subprocess.run, out: Path | None = None) -> dict:
    out = out or READINESS_FILE
    cmds = e0_commands(region, model_id)
    if not execute:
        print("# E0 readiness (NOT executed; add --execute). Two steps make one tiny Bedrock call each.")
        for label, argv in cmds:
            print(f"# {label}\n{shlex.join(argv)}")
        return {"status": "not_run"}
    rec: dict = {"status": "ok", "checked_at": datetime.now(timezone.utc).isoformat(), "region": region,
                 "model_id": model_id, "steps": {}, "findings": {}}
    for label, argv in cmds:
        proc = runner(argv, capture_output=True, text=True, timeout=120)
        step = {"argv": argv, "returncode": proc.returncode, "stderr": (proc.stderr or "")[:800]}
        try:
            step["output"] = json.loads(proc.stdout) if proc.stdout.strip() else None
        except json.JSONDecodeError:
            step["output"] = proc.stdout[:2000]
        rec["steps"][label] = step
        text = (proc.stderr or "") + (proc.stdout or "")
        if DAILY_QUOTA_MARKER in text.lower():
            rec["status"] = "quota_blocked"
            break
        if proc.returncode != 0 and label in {"identity", "inference_profile", "converse_smoke", "stream_smoke"}:
            rec["status"] = "failed"
            rec["failed_step"] = label
            break
    if rec["status"] == "ok":
        prof = rec["steps"]["inference_profile"].get("output") or {}
        rec["findings"]["profile_status"] = prof.get("status")
        if prof.get("status") != "ACTIVE":
            rec["status"] = "failed"
            rec["failed_step"] = "inference_profile_not_active"
        quotas = parse_quotas((rec["steps"]["quotas_nova_micro"].get("output") or []) + (rec["steps"]["quotas_per_day"].get("output") or []))
        rec["findings"]["quotas"] = quotas
        cw = rec["steps"].get("cloudwatch_metrics", {}).get("output") or {}
        rec["findings"]["cloudwatch_model_dimensions"] = cloudwatch_dimensions(cw, model_id) if isinstance(cw, dict) else {}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
    if rec["status"] == "quota_blocked":
        raise QuotaBlocked(f"'Too many tokens per day' during E0; recorded in {out}. Stop; do not retry.")
    return rec


def stream_smoke(region: str, model_id: str) -> dict:  # pragma: no cover - AWS
    from slc.reservation.client import invoke_stream, make_bedrock_client

    client = make_bedrock_client(region, max_workers=2, connect_timeout_s=5, read_timeout_s=30)
    ev = invoke_stream(client, model_id=model_id, prompt="Say hello in one short sentence.", max_tokens=16,
                       inference_config={"temperature": 0.0}, burndown_rate=1.0, meta={"purpose": "e0-stream-smoke"})
    print(json.dumps({k: ev[k] for k in ("http_status", "error_code", "ttft_ms", "input_tokens", "output_tokens", "stop_reason", "daily_quota_exhausted")}))
    if ev["daily_quota_exhausted"]:
        print("Too many tokens per day", file=sys.stderr)
        raise SystemExit(3)
    if not ev["success"]:
        raise SystemExit(2)
    return ev


def require_ready(path: Path | None = None, max_age_h: float = 6.0) -> dict:
    path = path or READINESS_FILE
    if not path.exists():
        raise SystemExit(f"no E0 record at {path}; run `python -m slc.reservation e0 --execute` first")
    rec = json.loads(path.read_text(encoding="utf-8"))
    if rec.get("status") != "ok":
        raise SystemExit(f"E0 status is {rec.get('status')!r}; refusing")
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(rec["checked_at"])).total_seconds() / 3600
    if age > max_age_h:
        raise SystemExit(f"E0 record is {age:.1f} h old; rerun E0")
    return rec
