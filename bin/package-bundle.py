#!/usr/bin/env python3
"""
package-bundle.py — create a portable zip for the Hermes agent-governance setup.

The zip intentionally includes source/config/templates and excludes runtime state,
audit logs, pycache, lock files, and other machine-local artifacts.

Usage:
  python3 bin/package-bundle.py
  python3 bin/package-bundle.py --out /tmp/hermes-agent-governance.zip
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import time
import zipfile

GOVDIR = Path(__file__).resolve().parents[1]
DEFAULT_DIST = GOVDIR / "dist"
ROOT_NAME = "agent-governance"

EXCLUDE_DIRS = {
    ".git",
    "state",
    "__pycache__",
    ".pytest_cache",
    "dist",
}
EXCLUDE_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".lock",
}
EXCLUDE_NAMES = {
    "blocked.log",
    "trace.log",
}


def should_include(path: Path) -> bool:
    rel = path.relative_to(GOVDIR)
    parts = set(rel.parts)
    if parts & EXCLUDE_DIRS:
        return False
    if path.name in EXCLUDE_NAMES:
        return False
    if path.suffix in EXCLUDE_SUFFIXES:
        return False
    if path.is_dir():
        return False
    return True


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Package portable agent-governance zip")
    parser.add_argument("--out", help="Output zip path. Defaults to dist/hermes-agent-governance-<timestamp>.zip")
    args = parser.parse_args()

    if args.out:
        out = Path(args.out).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
    else:
        DEFAULT_DIST.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = DEFAULT_DIST / f"hermes-agent-governance-{stamp}.zip"

    files = sorted(p for p in GOVDIR.rglob("*") if should_include(p))
    if not files:
        raise SystemExit("No files selected; refusing to create empty bundle")

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in files:
            rel = p.relative_to(GOVDIR)
            arc = str(Path(ROOT_NAME) / rel)
            info = zipfile.ZipInfo.from_file(p, arcname=arc)
            # Preserve executable bits for install.sh and hook/helper scripts.
            info.external_attr = (p.stat().st_mode & 0xFFFF) << 16
            with p.open("rb") as f:
                zf.writestr(info, f.read(), compress_type=zipfile.ZIP_DEFLATED)

    digest = sha256(out)
    checksum = out.with_suffix(out.suffix + ".sha256")
    checksum.write_text(f"{digest}  {out.name}\n", encoding="utf-8")

    print(f"Wrote {out}")
    print(f"Wrote {checksum}")
    print(f"Files included: {len(files)}")
    print(f"SHA256: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
