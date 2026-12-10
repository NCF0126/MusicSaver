#!/usr/bin/env python3
"""Dump a JSON inventory of audio files (tags, duration, size) for dedupe review.

Reads only tag headers, so it stays quick even on a slow USB stick.

Usage:
    python scripts/audio_inventory.py /media/john/ACURA_TSX > inv.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mutagen import File as MutagenFile

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wma", ".flac", ".ogg", ".opus", ".wav"}


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(argv[1])
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        row = {
            "path": str(path.relative_to(root)),
            "ext": path.suffix.lower(),
            "size": path.stat().st_size,
            "title": "",
            "artist": "",
            "album": "",
            "duration": None,
            "bitrate": None,
        }
        try:
            audio = MutagenFile(path)
        except Exception:  # noqa: BLE001 - corrupt header must not abort the sweep
            audio = None
        if audio is not None:
            tags = audio.tags or {}
            row["title"] = _text(tags.get("TIT2") or tags.get("title") or tags.get("\xa9nam"))
            row["artist"] = _text(
                tags.get("TPE1") or tags.get("artist") or tags.get("\xa9ART")
            )
            row["album"] = _text(tags.get("TALB") or tags.get("album") or tags.get("\xa9alb"))
            row["duration"] = round(float(getattr(audio.info, "length", 0.0) or 0.0), 2)
            row["bitrate"] = int(getattr(audio.info, "bitrate", 0) or 0)
        rows.append(row)

    json.dump(rows, sys.stdout, indent=1, ensure_ascii=False)
    print(file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
