#!/usr/bin/env python3
"""Ensure every MP3 in an output tree carries ID3v2.3 + ID3v1.1 tags.

The 2011 Acura TSX reads ID3v2.3 and falls back to ID3v1.1; older files in an
existing output tree may predate the v1 write, so this pass re-saves just the tag
block (audio is untouched). Files modified within --skip-recent seconds are left
alone so a running conversion is never raced.

    .venv/bin/python scripts/retag_output.py output
    .venv/bin/python scripts/retag_output.py output --dry-run
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.id3 import ID3, ID3NoHeaderError  # noqa: E402


def has_id3v1(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            fh.seek(-128, 2)
            return fh.read(3) == b"TAG"
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default="output")
    parser.add_argument(
        "--skip-recent",
        type=int,
        default=300,
        help="skip files modified in the last N seconds (default 300)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    files = sorted(root.rglob("*.mp3"))
    fixed = skipped = errors = 0
    now = time.time()

    for path in files:
        if has_id3v1(path):
            skipped += 1
            continue
        try:
            if now - path.stat().st_mtime < args.skip_recent:
                skipped += 1
                continue
            if not args.dry_run:
                ID3(str(path)).save(str(path), v1=2, v2_version=3)
            fixed += 1
        except ID3NoHeaderError:
            errors += 1
            print(f"no ID3v2 header: {path}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            errors += 1
            print(f"{path}: {type(exc).__name__}: {exc}", file=sys.stderr)

    verb = "would fix" if args.dry_run else "fixed"
    print(
        f"scanned {len(files)} · {verb} {fixed} · "
        f"already-ok/too-new {skipped} · errors {errors}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
