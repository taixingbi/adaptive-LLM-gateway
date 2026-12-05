"""Repository paths. Importing this module makes the shared platform importable.

Shared code (gateway admission + capacity controllers, loadgen tenants,
analysis metrics) is used in place; nothing is copied into this paper folder.
"""

from __future__ import annotations

import sys
from pathlib import Path

PAPER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PAPER_DIR.parents[1]
GATEWAY_DIR = REPO_ROOT / "gateway"
LOADGEN_DIR = REPO_ROOT / "loadgen"
ANALYSIS_DIR = REPO_ROOT / "analysis"
EXPERIMENTS_DIR = PAPER_DIR / "experiments"
CONFIG_DIR = EXPERIMENTS_DIR / "configs"
WORKLOAD_DIR = EXPERIMENTS_DIR / "workloads"
POLICY_DIR = EXPERIMENTS_DIR / "policies"
RUNS_DIR = EXPERIMENTS_DIR / "runs"
SUMMARIES_DIR = EXPERIMENTS_DIR / "summaries"
PLOTS_DIR = EXPERIMENTS_DIR / "plots"

for _p in (GATEWAY_DIR, LOADGEN_DIR, ANALYSIS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
