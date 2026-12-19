"""P3.1 A4 launch gate (AWS Lambda, python3.12). Invoked once by EventBridge Scheduler on Mon 2026-12-21 03:05 ET.

Starts the stopped P3.1 EC2 client only if every gate passes. It never calls Bedrock (CloudWatch, Service Quotas, STS,
EC2 and S3 only). The EC2 side (systemd p31-campaign.service) repeats the runner's own preflight and guards.

Event: {} for the real launch; {"dry_run": true} runs every gate but takes no lock and starts nothing.

Gates (all must pass):
  account        STS account == the personal research account
  approval       s3 control/approval.json: campaign approved, A4 approved, reschedule + design hashes match state/
  window         now inside the approved launch window (so a late firing cannot start a partial, unplanned run)
  quiet_3h       zero Bedrock invocations in the account (any model) over the last 3 h, and no other model active
  budget         ledger cost (A4: EC2 counted as 48 h) + EC2 until the end of the run + infra reserve + worst-case
                 Bedrock of the unrun sessions <= cost cap; requests cap; per-UTC-day token cap
  quota          applied cross-model daily quota unchanged; account rolling-24 h tokens + worst case of the next
                 UTC day's sessions <= quota - headroom
  campaign_state exactly the approved sessions are unrun; no done/halted marker
  ec2            instance stopped, tagged for P3.1, carries the reviewed instance profile
  lock           s3 control/launch.lock created with If-None-Match: * (a second launch is refused)
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

ACCOUNT = "751605536513"
REGION = "us-east-1"
INSTANCE = os.environ.get("P31_INSTANCE", "i-0e155e8538d1ef914")
BUCKET = os.environ.get("P31_BUCKET", "p31-campaign-751605536513-use1")
MODEL = "us.amazon.nova-micro-v1:0"
NS = "P31/Campaign"
PROFILE_NAME = "slc-capacity-ec2-client"
PROJECT_TAG = "p3-1-workload-capacity"
QUOTA_CODE = "L-E3F10727"


# ----------------------------------------------------------------------------- pure gate logic (unit-tested)
def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def gate_account(account: str) -> list[str]:
    return [] if account == ACCOUNT else [f"account {account} is not {ACCOUNT}"]


def gate_approval(appr: dict, resched_sha: str, design_hash: str) -> list[str]:
    p = []
    if appr.get("approved") is not True:
        p.append("campaign not approved")
    if "campaign" not in appr.get("scope", []):
        p.append("campaign not in approval scope")
    if appr.get("amendment_A4", {}).get("approved") is not True:
        p.append("amendment A4 not approved")
    if appr.get("reschedule_sha256") != resched_sha:
        p.append("reschedule.json differs from the approved one")
    if appr.get("design_hash") != design_hash:
        p.append("frozen design hash differs from the approved one")
    if appr.get("budget_usd") != 45:
        p.append("approved budget is not $45")
    return p


def gate_window(appr: dict, now: float) -> list[str]:
    w = appr.get("launch_window_ts", {})
    if not (w.get("from", 0) <= now <= w.get("until", 0)):
        return [f"now {now:.0f} outside the approved launch window {w}"]
    return []


def gate_quiet(account_invocations_3h: float, other_models_active: list[str]) -> list[str]:
    p = []
    if account_invocations_3h > 0:
        p.append(f"{account_invocations_3h:.0f} Bedrock invocations in the account in the last 3 h")
    if other_models_active:
        p.append(f"other Bedrock models active in the last 3 h: {other_models_active}")
    return p


def budget_projection(ledger: dict, plan: dict, now: float) -> dict:
    """Projected campaign total with the A4 EC2 correction (48 h already counted) plus everything still to come."""
    e = plan["ec2"]
    rate = e["usd_per_hour"] + e["ipv4_usd_per_hour"] + e["ebs_gb"] * e["ebs_usd_per_gb_month"] / 730
    ec2_counted = plan["a4_ec2_counted_h"] * rate
    ec2_to_come = max(0.0, (plan["run_end_ts"] - now) / 3600) * rate
    used = ledger["bedrock_usd"] + ledger["cloudwatch_usd"] + ec2_counted
    total = used + ec2_to_come + plan["infra_reserve_usd"] + plan["remaining_worst"]["usd"]
    return {"used_usd": round(used, 3), "ec2_to_come_usd": round(ec2_to_come, 3), "infra_reserve_usd": plan["infra_reserve_usd"],
            "bedrock_worst_usd": round(plan["remaining_worst"]["usd"], 3), "projected_total_usd": round(total, 3),
            "cap_usd": plan["caps"]["cost_usd_total"]}


def gate_budget(ledger: dict, plan: dict, now: float) -> tuple[list[str], dict]:
    p, c = [], plan["caps"]
    proj = budget_projection(ledger, plan, now)
    if proj["projected_total_usd"] > c["cost_usd_total"]:
        p.append(f"projected cost ${proj['projected_total_usd']} > cap ${c['cost_usd_total']}")
    if ledger["requests"] + plan["remaining_worst"]["requests"] > c["requests_total"]:
        p.append("requests cap")
    for day, tok in plan["remaining_worst"]["tokens_by_utc_day"].items():
        if ledger["by_utc_day"].get(day, 0) + tok > c["tokens_per_utc_day"]:
            p.append(f"per-UTC-day token cap on {day}")
    return p, proj


def gate_quota(applied_cross_model: float, account_24h_tokens: float, plan: dict) -> list[str]:
    q = plan["quota"]
    p = []
    if applied_cross_model != q["cross_model_tokens_per_day"]:
        p.append(f"applied cross-model quota {applied_cross_model} != {q['cross_model_tokens_per_day']}")
    nxt = max(plan["remaining_worst"]["tokens_by_utc_day"].values())
    lim = q["cross_model_tokens_per_day"] - q["headroom_tokens"]
    if account_24h_tokens + nxt > lim:
        p.append(f"rolling-24 h {account_24h_tokens / 1e6:.1f}M + worst next day {nxt / 1e6:.1f}M > {lim / 1e6:.0f}M")
    return p


def pending_sessions(sessions: list[dict], resched: dict) -> list[int]:
    """Indices still to run: latest record per index; a rescheduled index counts only rescheduled records (as the runner)."""
    done = {r["index"]: r["status"] for r in sessions if not (str(r["index"]) in resched and not r.get("rescheduled"))}
    return sorted(int(i) for i in resched if int(i) not in done)


def gate_campaign_state(sessions: list[dict], resched: dict, n_total: int, markers: list[str]) -> list[str]:
    p = []
    pend = pending_sessions(sessions, resched)
    if pend != sorted(int(i) for i in resched):
        p.append(f"pending sessions {pend} != approved reschedule {sorted(int(i) for i in resched)}")
    completed = {r["index"] for r in sessions if r["status"] == "completed"}
    if len(completed) + len(resched) != n_total:
        p.append(f"{len(completed)} completed + {len(resched)} rescheduled != {n_total}")
    if completed & {int(i) for i in resched}:
        p.append("a rescheduled session is already completed")
    for m in markers:
        p.append(f"marker present: {m}")
    return p


def gate_ec2(inst: dict) -> list[str]:
    p = []
    st = inst.get("State", {}).get("Name")
    if st != "stopped":
        p.append(f"instance state {st} (must be stopped)")
    if not inst.get("IamInstanceProfile", {}).get("Arn", "").endswith(f"instance-profile/{PROFILE_NAME}"):
        p.append("instance profile is not the reviewed one")
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
    if tags.get("Project") != PROJECT_TAG:
        p.append("instance not tagged for P3.1")
    return p


# ----------------------------------------------------------------------------- AWS I/O
def _s3_json(s3, key: str):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def _s3_exists(s3, key: str) -> bool:
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError:
        return False


def _cw_sum(cw, metric: str, start: float, end: float, period: int = 300) -> float:
    r = cw.get_metric_data(MetricDataQueries=[{"Id": "m", "MetricStat": {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": metric},
                                                                          "Period": period, "Stat": "Sum"}}],
                           StartTime=datetime.fromtimestamp(start, timezone.utc), EndTime=datetime.fromtimestamp(end, timezone.utc))
    return float(sum(sum(x["Values"]) for x in r["MetricDataResults"]))


def collect(sess, now: float) -> dict:  # pragma: no cover - AWS
    s3, cw = sess.client("s3"), sess.client("cloudwatch")
    raw = {k: _s3_json(s3, f"state/{k}") for k in ("ledger.json", "sessions.jsonl", "reschedule.json", "launch_plan.json")}
    ms = cw.list_metrics(Namespace="AWS/Bedrock", MetricName="Invocations", RecentlyActive="PT3H")["Metrics"]
    inst = sess.client("ec2").describe_instances(InstanceIds=[INSTANCE])["Reservations"][0]["Instances"][0]
    return {
        "account": sess.client("sts").get_caller_identity()["Account"],
        "approval": json.loads(_s3_json(s3, "control/approval.json")),
        "ledger": json.loads(raw["ledger.json"]),
        "sessions": [json.loads(x) for x in raw["sessions.jsonl"].decode().splitlines() if x.strip()],
        "reschedule": json.loads(raw["reschedule.json"])["start_ts"],
        "reschedule_sha256": sha256(raw["reschedule.json"]),
        "plan": json.loads(raw["launch_plan.json"]),
        "account_invocations_3h": _cw_sum(cw, "Invocations", now - 3 * 3600, now),
        "other_models_active": sorted({d["Value"] for m in ms for d in m["Dimensions"] if d["Name"] == "ModelId"} - {MODEL}),
        "account_24h_tokens": _cw_sum(cw, "InputTokenCount", now - 86400, now) + _cw_sum(cw, "OutputTokenCount", now - 86400, now),
        "applied_cross_model": sess.client("service-quotas").get_service_quota(ServiceCode="bedrock", QuotaCode=QUOTA_CODE)["Quota"]["Value"],
        "markers": [k for k in ("status/campaign_done.json", "status/campaign_halted.json", "control/launch.lock") if _s3_exists(s3, k)],
        "instance": inst,
    }


def evaluate(x: dict, now: float, dry_run: bool) -> dict:
    b_probs, proj = gate_budget(x["ledger"], x["plan"], now)
    markers = [m for m in x["markers"] if not (dry_run and m == "control/launch.lock")]
    g = {
        "account": gate_account(x["account"]),
        "approval": gate_approval(x["approval"], x["reschedule_sha256"], x["plan"]["design_hash"]),
        "window": [] if dry_run else gate_window(x["approval"], now),
        "quiet_3h": gate_quiet(x["account_invocations_3h"], x["other_models_active"]),
        "budget": b_probs,
        "quota": gate_quota(x["applied_cross_model"], x["account_24h_tokens"], x["plan"]),
        "campaign_state": gate_campaign_state(x["sessions"], x["reschedule"], x["plan"]["n_sessions_total"], markers),
        "ec2": gate_ec2(x["instance"]),
    }
    return {"gates": g, "passed": not any(g.values()), "budget_projection": proj,
            "observed": {"account_invocations_3h": x["account_invocations_3h"], "other_models_active": x["other_models_active"],
                         "account_24h_tokens": x["account_24h_tokens"], "applied_cross_model": x["applied_cross_model"],
                         "instance_state": x["instance"].get("State", {}).get("Name"), "markers": x["markers"]}}


def _metrics(cw, res: dict, dry_run: bool) -> None:  # pragma: no cover - AWS
    dims = [{"Name": "Mode", "Value": "dry_run" if dry_run else "launch"}]
    data = [{"MetricName": "LaunchGatePassed", "Dimensions": dims, "Value": 1.0 if res["passed"] else 0.0}]
    data += [{"MetricName": f"Gate_{k}", "Dimensions": dims, "Value": 0.0 if v else 1.0} for k, v in res["gates"].items()]
    cw.put_metric_data(Namespace=NS, MetricData=data)


def handler(event, context):  # pragma: no cover - AWS
    import boto3

    dry_run = bool((event or {}).get("dry_run"))
    sess = boto3.session.Session(region_name=REGION)
    s3, cw = sess.client("s3"), sess.client("cloudwatch")
    now = time.time()
    res = {"utc": datetime.now(timezone.utc).isoformat(), "dry_run": dry_run, "instance": INSTANCE}
    try:
        res.update(evaluate(collect(sess, now), now, dry_run))
    except Exception as exc:  # noqa: BLE001 - any failure to verify is a failed gate
        res.update({"passed": False, "gates": {"collect": [f"{type(exc).__name__}: {exc}"[:500]]}})
    import botocore
    lock_ok = "IfNoneMatch" in s3.meta.service_model.operation_model("PutObject").input_shape.members
    res["gates"]["lock_supported"] = [] if lock_ok else [f"botocore {botocore.__version__} lacks S3 conditional writes"]
    res["passed"] = res["passed"] and lock_ok
    res["runtime"] = {"boto3": boto3.__version__, "botocore": botocore.__version__}
    res["action"] = "none (dry run)" if dry_run else "none (gate failed)"
    if res["passed"] and not dry_run:
        try:
            s3.put_object(Bucket=BUCKET, Key="control/launch.lock", IfNoneMatch="*",
                          Body=json.dumps({"utc": res["utc"], "instance": INSTANCE, "request_id": getattr(context, "aws_request_id", None)}).encode())
        except s3.exceptions.ClientError as exc:
            res.update({"passed": False, "action": f"refused: launch lock exists ({exc.response['Error']['Code']})"})
        else:
            st = sess.client("ec2").start_instances(InstanceIds=[INSTANCE])["StartingInstances"][0]
            res["action"] = f"started {INSTANCE}: {st['PreviousState']['Name']} -> {st['CurrentState']['Name']}"
    key = f"status/launch_gate{'_dryrun' if dry_run else ''}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    body = json.dumps(res, indent=1, default=str).encode()
    s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    if not dry_run:
        s3.put_object(Bucket=BUCKET, Key="status/launch_gate.json", Body=body)
    try:
        _metrics(cw, res, dry_run)
    except Exception as exc:  # noqa: BLE001
        res["metrics_error"] = str(exc)[:200]
    print(json.dumps(res, default=str))
    return res
