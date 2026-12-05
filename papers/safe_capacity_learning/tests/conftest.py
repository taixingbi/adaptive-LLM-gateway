from __future__ import annotations

from pathlib import Path

import pytest

import slc  # noqa: F401  (path setup for shared platform code)

SHORT_WORKLOAD = """
name: test_short
family: test
duration_s: 90
victim: tenant-007
segments:
  - {name: a, start_s: 0,  end_s: 30, rpm: 300, input_tokens: 500,  max_tokens: 64}
  - {name: b, start_s: 30, end_s: 60, rpm: 300, input_tokens: 5000, max_tokens: 256,
     tenant_multipliers: {tenant-007: 10}}
  - {name: c, start_s: 60, end_s: 90, rpm: 300, input_tokens: 500,  max_tokens: 64}
background:
  # Rolling 60 s provider meter: 6M TPM from t=10 overloads H=3M from about t=40.
  - {start_s: 10, end_s: 80, sim_tpm: 6000000, concurrency: 8}
"""


@pytest.fixture(scope="session")
def short_workload_text() -> str:
    return SHORT_WORKLOAD


@pytest.fixture
def short_workload(tmp_path: Path) -> Path:
    p = tmp_path / "test_short.yaml"
    p.write_text(SHORT_WORKLOAD, encoding="utf-8")
    return p
