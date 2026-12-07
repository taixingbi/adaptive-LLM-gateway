"""Paths. Importing this makes the validated Bedrock client (papers/safe_capacity_learning, slc.*) and the
P3.0 helpers (papers/p3_temporal_variability, p3.*) importable. Both are reused in place, unmodified."""

from __future__ import annotations

import sys
from pathlib import Path

STUDY_DIR = Path(__file__).resolve().parents[1]
PAPERS_DIR = STUDY_DIR.parent
SLC_DIR = PAPERS_DIR / "safe_capacity_learning"
P3_DIR = PAPERS_DIR / "p3_temporal_variability"
CONFIG_DIR = STUDY_DIR / "configs"
RUNS_DIR = STUDY_DIR / "experiments" / "runs"
PLOTS_DIR = STUDY_DIR / "experiments" / "plots"
SUMMARIES_DIR = STUDY_DIR / "experiments" / "summaries"

for d in (SLC_DIR, P3_DIR):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))
