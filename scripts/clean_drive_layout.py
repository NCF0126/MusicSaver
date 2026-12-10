#!/usr/bin/env python3
"""Remove stray artist/album folders from a car stick, keeping Disc folders + art.

The old live-copy path mirrored the output tree, which left one folder per artist
on the drive (and broke the head unit's 255-folder budget).  This clears only the
entries that are *not* ``Disc NN`` folders and *not* image files (car wallpapers),
and records everything it removes.

    python scripts/clean_drive_layout.py /media/john/ACURA_TSX2 --apply
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif"}
KEEP_DIR_PREFIX = "disc "


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root")
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--reset", action="store_true",
                    help="remove every song AND every folder, keeping only the images")
    ap.add_argument("--log", default="", help="write the removed paths here")
    args = ap.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    keep: list[Path] = []
    remove: list[Path] = []
    for entry in sorted(root.iterdir()):
        name = entry.name
        if entry.is_file() and entry.suffix.lower() in IMAGE_EXTS:
            keep.append(entry)
            continue
        if args.reset:
            remove.append(entry)
            continue
        if entry.is_dir() and name.casefold().startswith(KEEP_DIR_PREFIX):
            keep.append(entry)
            continue
        remove.append(entry)

    audio = sum(1 for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".mp3")
    stray = [p for p in remove if p.is_dir()]
    stray_audio = sum(1 for p in remove if p.is_dir() for _ in p.rglob("*.mp3"))
    print(f"drive      : {root}")
    print(f"keep       : {len(keep)} entries ({sum(1 for e in keep if e.is_dir())} Disc folders, "
          f"{sum(1 for e in keep if e.is_file())} images)")
    print(f"remove     : {len(remove)} entries ({len(stray)} folders holding {stray_audio} songs)")
    print(f"audio now  : {audio} songs")

    if not args.apply:
        print("\ndry run — pass --apply to delete")
        for entry in remove[:10]:
            print(f"   - {entry.name}")
        return 0

    removed_audio = 0
    for entry in remove:
        if entry.is_dir():
            removed_audio += sum(1 for _ in entry.rglob("*.mp3"))
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass

    remaining = sum(1 for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".mp3")
    print(f"\nremoved    : {len(remove)} entries, {removed_audio} stray songs")
    print(f"audio left : {remaining} songs")

    if args.log:
        Path(args.log).write_text(
            "\n".join(str(p) for p in remove) + "\n", encoding="utf-8"
        )
        print(f"log        : {args.log}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
