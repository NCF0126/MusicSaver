#!/usr/bin/env python3
"""Audit the library for clean/edited versions of songs that have an explicit release.

For every MP3 in the library this queries the Deezer catalogue for candidates
matching the file's artist and title (same studio take), and records whether an
*explicit* variant of that recording exists.  The advisory tag already on the
file says what the resolver believed; this audit finds files where the
catalogue has an explicit release but the file is not tagged explicit (or the
file's duration disagrees with the explicit album master, e.g. a 3:37 radio
edit of a 4:13 explicit album track).

Run:
    .venv/bin/python scripts/explicit_audit.py [--library output/library-v2]

Writes output/library-v2/.logs/explicit-audit.json and prints a summary.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.enrich import (  # noqa: E402
    API_ROOT,
    MetadataLookup,
    _base_title,
    artists_match,
    clean_title,
    take_kind,
)
from engine.text import normalize  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402
from mutagen.mp3 import MP3  # noqa: E402


def _core(text: str) -> str:
    """Raw text before the first bracket, normalised."""
    return normalize(re.split(r"[\(\[]", text, 1)[0])


def _same_song(file_title: str, result: dict) -> bool:
    """Title match that tolerates remaster/feat suffixes but not other takes."""
    from difflib import SequenceMatcher

    base = _base_title(result) or str(result.get("title") or "")
    raw = clean_title(file_title) or file_title
    a = normalize(raw)
    b = normalize(base)
    if not a or not b:
        return False
    if a == b:
        return True
    if _core(raw) and _core(raw) == _core(base):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.90


def _duration_close(file_len: float, result_len) -> bool:
    try:
        rd = float(result_len)
    except (TypeError, ValueError):
        return True  # unknown duration: let the title/artist decide
    return abs(rd - file_len) <= max(12.0, 0.06 * max(rd, file_len))


def _album_key(text: str) -> str:
    return normalize(clean_title(text) or text)


def audit(library: Path, limit: int = 30) -> dict:
    lookup = MetadataLookup(min_interval=0.12)
    rows = []
    files = sorted(library.rglob("*.mp3"))
    for i, path in enumerate(files, 1):
        tags = ID3(path)
        artist = str(tags.get("TPE1").text[0]) if tags.get("TPE1") else ""
        title = str(tags.get("TIT2").text[0]) if tags.get("TIT2") else path.stem
        album = str(tags.get("TALB").text[0]) if tags.get("TALB") else ""
        adv = tags.get("TXXX:ITUNESADVISORY")
        advisory = str(adv.text[0]) if adv else None
        try:
            length = float(MP3(path).info.length)
        except Exception:  # noqa: BLE001 - a broken file is reported, not fatal
            length = 0.0
        query = f"{artist} {clean_title(title) or title}".strip()
        url = f"{API_ROOT}/search?q={urllib.parse.quote(query)}&limit={limit}"
        data = lookup._get_json(url)
        results = list((data or {}).get("data") or [])
        matched = [
            r
            for r in results
            if artists_match(artist, str((r.get("artist") or {}).get("name") or ""))
            and _same_song(title, r)
            and take_kind(str(r.get("title") or "")) == take_kind(title)
        ]
        explicit = [r for r in matched if r.get("explicit_lyrics") is True]
        album_key = _album_key(album)
        # rank explicit candidates: playlist-album match first, then closeness
        # to the file duration, so the fixer gets the album master when possible
        def rank(r):
            r_album = _album_key(str((r.get("album") or {}).get("title") or ""))
            album_hit = 1 if album_key and r_album == album_key else 0
            dur = r.get("duration") or 0
            return (album_hit, -abs(float(dur) - length), dur)

        explicit.sort(key=rank, reverse=True)
        candidates = []
        for r in explicit:
            candidates.append(
                {
                    "title": str(r.get("title") or ""),
                    "album": str((r.get("album") or {}).get("title") or ""),
                    "duration": r.get("duration"),
                }
            )
        row = {
            "path": str(path.relative_to(library)),
            "artist": artist,
            "title": title,
            "album": album,
            "duration": round(length, 1),
            "advisory": advisory,
            "matched": len(matched),
            "explicit_available": bool(explicit),
            "explicit_close": any(_duration_close(length, r.get("duration")) for r in explicit),
            "tag_explicit": advisory == "1",
            "explicit_candidates": candidates[:5],
        }
        rows.append(row)
        if i % 50 == 0:
            print(f"[{time.strftime('%H:%M:%S')}] {i}/{len(files)}", flush=True)
    return {"generated_at": time.time(), "rows": rows}


def summarise(rows: list[dict]) -> dict:
    groups = {
        "files": len(rows),
        "explicit_available": sum(1 for r in rows if r["explicit_available"]),
        "suspects_untagged_or_clean": sum(
            1 for r in rows if r["explicit_available"] and not r["tag_explicit"]
        ),
        "tagged_explicit_but_duration_differs": sum(
            1 for r in rows if r["explicit_available"] and r["tag_explicit"] and not r["explicit_close"]
        ),
        "tagged_explicit_and_duration_matches": sum(
            1 for r in rows if r["explicit_available"] and r["tag_explicit"] and r["explicit_close"]
        ),
        "untagged_or_clean_but_duration_matches": sum(
            1 for r in rows if r["explicit_available"] and not r["tag_explicit"] and r["explicit_close"]
        ),
        "no_explicit_release_found": sum(1 for r in rows if not r["explicit_available"]),
    }
    return groups


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--library", default="output/library-v2")
    args = ap.parse_args()
    library = Path(args.library)
    result = audit(library)
    result["summary"] = summarise(result["rows"])
    out = library / ".logs" / "explicit-audit.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result["summary"], indent=1))
    print("wrote", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
