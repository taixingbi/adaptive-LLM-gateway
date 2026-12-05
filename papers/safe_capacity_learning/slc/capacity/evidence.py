"""Raw-evidence manifests: sha256, byte size and line count of every raw file.

    python -m slc.capacity.evidence write  [--root DIR] [--out FILE]
    python -m slc.capacity.evidence verify [--root DIR] [--manifest FILE]

`write` refuses to overwrite an existing manifest. `verify` exits 1 if any
file is missing, changed or added. The manifest is small and tracked in git;
the raw data (experiments/runs/) is git-ignored and archived separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from slc.paths import EXPERIMENTS_DIR, PAPER_DIR, RUNS_DIR

WINDOW2_ROOT = RUNS_DIR / "reservation" / "aws" / "overnight"
EVIDENCE_DIR = EXPERIMENTS_DIR / "evidence"
WINDOW2_MANIFEST = EVIDENCE_DIR / "window2_raw_manifest.json"


def sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while b := fh.read(chunk):
            h.update(b)
    return h.hexdigest()


def _lines(path: Path) -> int | None:
    if path.suffix not in {".jsonl", ".log", ".csv"}:
        return None
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def scan(root: Path) -> dict[str, dict]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.startswith(".") and p.suffix != ".tmp":
            out[str(p.relative_to(root))] = {"sha256": sha256(p), "bytes": p.stat().st_size, "lines": _lines(p)}
    return out


def build(root: Path) -> dict:
    files = scan(root)
    return {"root": str(root.relative_to(PAPER_DIR)) if root.is_relative_to(PAPER_DIR) else str(root),
            "created_utc": datetime.now(timezone.utc).isoformat(), "n_files": len(files),
            "total_bytes": sum(f["bytes"] for f in files.values()), "files": files}


def diff(manifest: dict, root: Path) -> dict[str, list[str]]:
    now = scan(root)
    old = manifest["files"]
    return {"missing": sorted(set(old) - set(now)), "added": sorted(set(now) - set(old)),
            "changed": sorted(k for k in set(old) & set(now) if old[k]["sha256"] != now[k]["sha256"])}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["write", "verify"])
    ap.add_argument("--root", type=Path, default=WINDOW2_ROOT)
    ap.add_argument("--manifest", "--out", dest="manifest", type=Path, default=WINDOW2_MANIFEST)
    a = ap.parse_args(argv)
    if a.cmd == "write":
        if a.manifest.exists():
            print(f"refusing to overwrite {a.manifest}", file=sys.stderr)
            return 1
        m = build(a.root)
        a.manifest.parent.mkdir(parents=True, exist_ok=True)
        a.manifest.write_text(json.dumps(m, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {a.manifest}: {m['n_files']} files, {m['total_bytes']} bytes")
        return 0
    d = diff(json.loads(a.manifest.read_text(encoding="utf-8")), a.root)
    print(json.dumps(d, indent=1))
    return 1 if any(d.values()) else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
