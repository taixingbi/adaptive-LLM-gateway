"""Read-only applied-quota verification (E0.1).

A region's quotas count as VERIFIED only if:
  * every required quota has a non-zero applied value with no ErrorReason;
  * two readings at least `min_gap_s` apart agree exactly (stability).

Defaults (get-aws-default-service-quota) are recorded but are never used
in place of applied values. Billable stages (smoke, calibration, E1-L) call
require_verified_quotas() first.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from slc.paths import RUNS_DIR

QUOTA_CODES = {
    "cris_tpm": "L-DC7FF66C",
    "cris_rpm": "L-3F110E0F",
    "model_tokens_per_day": "L-D2912E70",
    "cross_model_tokens_per_day": "L-E3F10727",
}
RECORD = RUNS_DIR / "reservation" / "quota_readings.jsonl"


def read_quotas(region: str, *, profile: str | None = None, runner=subprocess.run) -> dict:
    """One read-only reading: applied values, error reasons and defaults."""
    base = ["aws"] + (["--profile", profile] if profile else [])
    out = {"region": region, "profile": profile or "default", "read_at": datetime.now(timezone.utc).isoformat(), "quotas": {}}
    for name, code in QUOTA_CODES.items():
        row: dict = {"code": code}
        p = runner(base + ["service-quotas", "get-service-quota", "--service-code", "bedrock", "--quota-code", code,
                           "--region", region, "--output", "json"], capture_output=True, text=True, timeout=60)
        if p.returncode == 0:
            q = json.loads(p.stdout)["Quota"]
            row.update({"applied": q.get("Value"), "adjustable": q.get("Adjustable"), "error_reason": q.get("ErrorReason")})
        else:
            row.update({"applied": None, "read_error": (p.stderr or "")[:300]})
        d = runner(base + ["service-quotas", "get-aws-default-service-quota", "--service-code", "bedrock", "--quota-code", code,
                           "--region", region, "--output", "json"], capture_output=True, text=True, timeout=60)
        row["default"] = json.loads(d.stdout)["Quota"].get("Value") if d.returncode == 0 else None
        out["quotas"][name] = row
    return out


def append_reading(reading: dict, path: Path | None = None) -> None:
    path = path or RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(reading) + "\n")


def load_readings(path: Path | None = None) -> list[dict]:
    path = path or RECORD
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def assess(readings: list[dict], region: str, *, min_gap_s: float = 1800.0,
           required=("cris_tpm", "cris_rpm", "cross_model_tokens_per_day")) -> dict:
    """Verified only with two agreeing, non-zero, error-free readings >= min_gap_s apart."""
    rs = [r for r in readings if r["region"] == region]
    reasons = []
    if len(rs) < 2:
        reasons.append("fewer than two readings")
    latest = rs[-1] if rs else None
    if latest:
        for name in required:
            q = latest["quotas"].get(name, {})
            if q.get("applied") in (None, 0, 0.0):
                reasons.append(f"{name} applied value is {q.get('applied')!r}")
            if q.get("error_reason"):
                reasons.append(f"{name} has ErrorReason {q['error_reason']}")
    if len(rs) >= 2:
        first = None
        t_last = datetime.fromisoformat(rs[-1]["read_at"])
        for r in reversed(rs[:-1]):
            if (t_last - datetime.fromisoformat(r["read_at"])).total_seconds() >= min_gap_s:
                first = r
                break
        if first is None:
            reasons.append(f"no earlier reading at least {min_gap_s:.0f} s before the latest")
        else:
            for name in required:
                a, b = first["quotas"].get(name, {}).get("applied"), rs[-1]["quotas"].get(name, {}).get("applied")
                if a != b:
                    reasons.append(f"{name} changed: {a} -> {b}")
    values = {n: (latest["quotas"][n].get("applied") if latest else None) for n in QUOTA_CODES}
    return {"region": region, "verified": not reasons, "reasons": reasons, "latest_applied": values,
            "defaults_for_reference_only": {n: (latest["quotas"][n].get("default") if latest else None) for n in QUOTA_CODES}}


def require_verified_quotas(region: str, path: Path | None = None) -> dict:
    a = assess(load_readings(path), region)
    if not a["verified"]:
        raise SystemExit(f"applied quotas in {region} are not verified: " + "; ".join(a["reasons"]))
    return a
