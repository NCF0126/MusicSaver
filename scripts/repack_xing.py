#!/usr/bin/env python3
"""Losslessly strip the Xing/Info header from every MP3 under a folder.

Usage:
    .venv/bin/python scripts/repack_xing.py /home/john/MusicSaver/output
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.transcoder import strip_xing_header  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", help="folder to scan for *.mp3")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    files = sorted(p for p in root.rglob("*.mp3") if p.is_file())
    ok = fail = 0
    for index, path in enumerate(files, start=1):
        if args.dry_run:
            print(f"[dry] {path}")
            continue
        try:
            strip_xing_header(path)
            ok += 1
        except Exception as exc:  # noqa: BLE001 - keep going; report at the end
            fail += 1
            print(f"FAIL {path}: {exc}", file=sys.stderr)
        if index % 50 == 0 or index == len(files):
            print(f"{index}/{len(files)} ok={ok} fail={fail}", flush=True)

    print(f"done: ok={ok} fail={fail} of {len(files)}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
