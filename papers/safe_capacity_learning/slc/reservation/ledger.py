"""Overnight budget ledger and experiment manifest (persistent, resumable).

Every billable experiment: ledger.check(plan) before, ledger.record(...) after.
Totals use measured usage (input/output tokens from Bedrock usage metadata);
throttled requests count as requests with zero tokens.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from slc.paths import CONFIG_DIR, REPO_ROOT, RUNS_DIR

ROOT = RUNS_DIR / "reservation" / "aws" / "overnight"
LEDGER = ROOT / "ledger.json"
MANIFEST = ROOT / "manifest.jsonl"


def config() -> dict:
    return yaml.safe_load((CONFIG_DIR / "overnight.yaml").read_text(encoding="utf-8"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def git_commit() -> str:
    try:
        c = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no", "--", "papers"], cwd=REPO_ROOT, text=True).strip()
        return c + ("+dirty" if dirty else "")
    except Exception:  # noqa: BLE001
        return "unknown"


class Ledger:
    def __init__(self, path: Path = LEDGER, cfg: dict | None = None) -> None:
        self.path = path
        self.cfg = cfg or config()
        if path.exists():
            self.state = json.loads(path.read_text(encoding="utf-8"))
        else:
            self.state = {"started_utc": self.cfg["started_utc"], "totals": {"requests": 0, "input_tokens": 0, "output_tokens": 0,
                          "cost_usd": 0.0, "other_cost_usd": 0.0}, "experiments": {}}

    # -- accounting ----------------------------------------------------------
    @property
    def totals(self) -> dict:
        return self.state["totals"]

    def tokens(self) -> int:
        return self.totals["input_tokens"] + self.totals["output_tokens"]

    def deadline(self) -> datetime:
        start = datetime.fromisoformat(self.state["started_utc"])
        return start + timedelta(hours=self.cfg["limits"]["runtime_h"])

    def check(self, *, requests: float, tokens: float, cost_usd: float, minutes: float) -> tuple[bool, str]:
        lim, m = self.cfg["limits"], self.cfg["safety_margin"]
        t = self.totals
        if t["requests"] + requests > lim["requests"] - m["requests"]:
            return False, f"requests {t['requests']}+{requests:.0f} would exceed {lim['requests']} - margin"
        if self.tokens() + tokens > lim["tokens"] - m["tokens"]:
            return False, f"tokens {self.tokens()}+{tokens:.0f} would exceed {lim['tokens']} - margin"
        if t["cost_usd"] + t["other_cost_usd"] + cost_usd > lim["cost_usd"] - m["cost_usd"]:
            return False, f"cost ${t['cost_usd']:.2f}+${cost_usd:.2f} would exceed ${lim['cost_usd']} - margin"
        if _now() + timedelta(minutes=minutes + m["runtime_min"]) > self.deadline():
            return False, f"not enough runtime left before {self.deadline().isoformat()}"
        return True, "ok"

    def record_events(self, exp_id: str, events: list[dict]) -> dict:
        pr = self.cfg["pricing_usd_per_million"]
        tin = sum(int(e.get("input_tokens") or 0) for e in events)
        tout = sum(int(e.get("output_tokens") or 0) for e in events)
        cost = tin / 1e6 * pr["input"] + tout / 1e6 * pr["output"]
        t = self.totals
        t["requests"] += len(events)
        t["input_tokens"] += tin
        t["output_tokens"] += tout
        t["cost_usd"] += cost
        usage = {"requests": len(events), "input_tokens": tin, "output_tokens": tout, "cost_usd": cost}
        self.state["experiments"].setdefault(exp_id, {}).setdefault("usage", {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
        u = self.state["experiments"][exp_id]["usage"]
        for k in u:
            u[k] += usage[k]
        self.save()
        return usage

    def record_usage(self, exp_id: str, *, requests: int, input_tokens: int, output_tokens: int) -> dict:
        pr = self.cfg["pricing_usd_per_million"]
        cost = input_tokens / 1e6 * pr["input"] + output_tokens / 1e6 * pr["output"]
        t = self.totals
        t["requests"] += requests
        t["input_tokens"] += input_tokens
        t["output_tokens"] += output_tokens
        t["cost_usd"] += cost
        u = self.state["experiments"].setdefault(exp_id, {}).setdefault(
            "usage", {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
        u["requests"] += requests
        u["input_tokens"] += input_tokens
        u["output_tokens"] += output_tokens
        u["cost_usd"] += cost
        self.save()
        return u

    def mark(self, exp_id: str, status: str, **info) -> None:
        e = self.state["experiments"].setdefault(exp_id, {})
        e.update({"status": status, "updated_utc": _now().isoformat(), **info})
        self.save()

    def completed(self, exp_id: str) -> bool:
        return self.state["experiments"].get(exp_id, {}).get("status") == "done"

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, default=str), encoding="utf-8")
        tmp.replace(self.path)


def manifest_entry(exp_id: str, *, config_obj: dict, seeds: dict, started: datetime, ended: datetime, usage: dict,
                   validation: dict, raw_paths: list[str], extra: dict | None = None, path: Path = MANIFEST) -> dict:
    cfg = config()
    entry = {
        "experiment": exp_id, "config": config_obj, "git_commit": git_commit(), "seeds": seeds,
        "aws_account": cfg["account"], "source_region": cfg["source_region"], "model_id": cfg["model_id"],
        "identity": cfg["identities"]["invoke"], "quotas": cfg["verified_quotas"],
        "start_utc": started.isoformat(), "end_utc": ended.isoformat(), "usage": usage,
        "validation": validation, "raw_data": raw_paths, **(extra or {}),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")
    return entry
