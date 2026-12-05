"""Run metadata: provenance for every run directory."""

from __future__ import annotations

import hashlib
import platform
import subprocess
from datetime import datetime, timezone

from slc.paths import CONFIG_DIR, REPO_ROOT

REQUIRED_METADATA = (
    "run_id",
    "mode",
    "campaign",
    "scenario",
    "workload_family",
    "policy",
    "controller",
    "gateway_policy",
    "workload_seed",
    "policy_seed",
    "sim_seed",
    "git_commit",
    "git_dirty",
    "aws_region",
    "model_id",
    "backend",
    "timestamp_utc",
    "workload_fingerprint",
    "config_sha256",
    "python_version",
    "warm_start",
    "duration_s",
    "n_requests",
    "n_decisions",
)


def git_state() -> tuple[str, bool]:
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain", "--untracked-files=no"], cwd=REPO_ROOT, text=True
            ).strip()
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True
    return commit, dirty


def config_hashes() -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:16] for p in sorted(CONFIG_DIR.glob("*.yaml"))
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_metadata(**fields) -> dict:
    commit, dirty = git_state()
    meta = {
        "git_commit": commit,
        "git_dirty": dirty,
        "timestamp_utc": utc_now(),
        "config_sha256": config_hashes(),
        "python_version": platform.python_version(),
    }
    meta.update(fields)
    missing = [k for k in REQUIRED_METADATA if k not in meta]
    if missing:
        raise ValueError(f"run metadata missing: {missing}")
    return meta
