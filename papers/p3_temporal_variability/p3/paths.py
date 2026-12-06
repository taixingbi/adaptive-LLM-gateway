"""Paths. Importing this makes the validated Bedrock client of papers/safe_capacity_learning importable.

P3 reuses, in place and unmodified: slc.reservation.client.invoke_stream / make_bedrock_client
(ConverseStream, SDK retries off, request id + x-amz headers recorded), slc.reservation.prompts
(the operations-notes prompt family) and slc.capacity.realistic host instrumentation.
"""

from __future__ import annotations

import sys
from pathlib import Path

STUDY_DIR = Path(__file__).resolve().parents[1]
PAPERS_DIR = STUDY_DIR.parent
SLC_DIR = PAPERS_DIR / "safe_capacity_learning"
CONFIG_DIR = STUDY_DIR / "configs"
RUNS_DIR = STUDY_DIR / "experiments" / "runs"
PLOTS_DIR = STUDY_DIR / "experiments" / "plots"
SUMMARIES_DIR = STUDY_DIR / "experiments" / "summaries"

if str(SLC_DIR) not in sys.path:
    sys.path.insert(0, str(SLC_DIR))
