#!/usr/bin/env python3
"""Fill a missing TALB tag from Deezer and move the file into its album folder.

About a hundred files in ``output/library-v2`` were converted without album
metadata (the lookup failed or the row had no match at the time), so they still
sit under ``Artist/Unknown Album``.  This pass looks each one up again, accepts
the result only when the artist and the file's real duration agree with the
catalogue entry, writes TALB (all other tags untouched) and moves the file to
``Artist/<album>/<title>.mp3`` with the same word-aware naming as the converter.

    .venv/bin/python scripts/fill_albums.py            # dry run
    .venv/bin/python scripts/fill_albums.py --apply
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.id3 import ID3, TALB  # noqa: E402
from mutagen.mp3 import MP3  # noqa: E402

from engine.dedupe import song_key  # noqa: E402
from engine.enrich import (  # noqa: E402
    MetadataLookup,
    artists_match,
    duration_matches,
    primary_artist,
)
from engine.text import clean_title, normalize, smart_component  # noqa: E402


def load_exclusions(path: Path) -> set[str]:
    keys: set[str] = set()
    if not path.is_file():
        return keys
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and " - " in line:
            artist, title = line.split(" - ", 1)
            keys.add(song_key(artist.strip(), title.strip()))
    return keys


def load_playlist(path: Path) -> dict[str, list[dict]]:
    """CSV rows grouped by normalized primary artist, for authoritative albums."""
    rows: dict[str, list[dict]] = {}
    if not path.is_file():
        return rows
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            artist = row.get("artist") or ""
            if not artist:
                continue
            rows.setdefault(normalize(primary_artist(artist)), []).append(row)
    return rows


def playlist_album(
    playlist: dict[str, list[dict]], artist: str, title: str
) -> tuple[str, str] | None:
    """Best matching CSV (song, album) for this artist/title, or None."""
    best, best_score = None, 0.0
    want = normalize(clean_title(title)) or normalize(title)
    for row in playlist.get(normalize(primary_artist(artist)), []):
        have = normalize(clean_title(row.get("name") or "")) or normalize(row.get("name") or "")
        score = SequenceMatcher(None, want, have).ratio()
        if score > best_score:
            best, best_score = row, score
    if best is None or best_score < 0.80 or not best.get("album"):
        return None
    return str(best["name"]), str(best["album"])


def tag(tags, key):
    frame = tags.get(key)
    return str(frame.text[0]).strip() if frame is not None and getattr(frame, "text", None) else ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default="output/library-v2")
    parser.add_argument("--exclude", default="curation_exclude.txt")
    parser.add_argument("--playlist", default="/home/john/spotdl/my_playlist.csv")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    exclusions = load_exclusions(Path(args.exclude).resolve())
    playlist = load_playlist(Path(args.playlist))
    lookup = MetadataLookup(cache_path=".state/album-backfill-cache.json")
    if not lookup.enabled:
        print("metadata lookup is disabled (MUSICSAVER_METADATA)", file=sys.stderr)
        return 2

    plan, skipped = [], []
    for path in sorted(root.rglob("Unknown Album/*.mp3")):
        rel = path.relative_to(root)
        artist_dir = rel.parts[0]
        tags = ID3(path)
        album = tag(tags, "TALB")
        if album:
            skipped.append((str(rel), "already has TALB"))
            continue
        title = tag(tags, "TIT2") or path.stem
        if song_key(artist_dir, title) in exclusions or song_key(rel.parts[0], path.stem) in exclusions:
            skipped.append((str(rel), "excluded house track"))
            continue
        try:
            seconds = float(MP3(path).info.length)
        except Exception:
            seconds = None
        # The playlist CSV is the album the user actually saved, so it wins
        # over a secondary catalogue hit (which is often a greatest-hits CD).
        album = None
        source = ""
        matched = playlist_album(playlist, artist_dir, title)
        if matched is not None:
            album, source = matched[1], "csv"
        else:
            md = lookup.lookup(artist_dir, title)
            if md is not None and md.album:
                if md.artist and not artists_match(artist_dir, md.artist):
                    skipped.append((str(rel), f"catalogue artist differs: {md.artist}"))
                    continue
                if seconds and md.duration and not duration_matches(seconds, md.duration):
                    skipped.append(
                        (str(rel), f"duration {seconds:.0f}s != catalogue {md.duration:.0f}s")
                    )
                    continue
                album, source = md.album, "deezer"
        if not album:
            skipped.append((str(rel), "no album in playlist or catalogue"))
            continue
        target = Path(
            smart_component(artist_dir, 48),
            smart_component(album, 48),
            smart_component(clean_title(title), 60) + ".mp3",
        )
        plan.append(
            {
                "from": rel.as_posix(),
                "to": target.as_posix(),
                "album": album,
                "source": source,
                "file_duration": seconds,
            }
        )

    targets = {p["to"] for p in plan}
    conflicts = []
    for item in plan:
        if (root / item["to"]).exists():
            conflicts.append(item)
    clean = [p for p in plan if p not in conflicts]

    print(f"files to fill+move: {len(clean)}")
    print(f"conflicts (left alone): {len(conflicts)}")
    print(f"skipped: {len(skipped)}")
    for item in clean[:10]:
        print(f"  {item['from']}\n    -> {item['to']}")
    if len(clean) > 10:
        print(f"  ... {len(clean) - 10} more")
    for item in conflicts:
        print(f"  CONFLICT {item['from']} -> {item['to']}")
    for rel, why in skipped[:10]:
        print(f"  SKIP {rel}: {why}")

    errors = []
    if args.apply:
        for item in clean:
            src, dst = root / item["from"], root / item["to"]
            try:
                tags = ID3(src)
                tags.delall("TALB")
                tags.add(TALB(encoding=1, text=[item["album"]]))
                tags.save(src, v1=2, v2_version=3)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    raise FileExistsError(dst)
                os.rename(src, dst)
            except OSError as exc:
                errors.append(f"{item['from']} -> {item['to']}: {exc}")
        print(f"applied: {len(clean) - len(errors)}; errors: {len(errors)}")
        for err in errors:
            print(f"  ERROR {err}", file=sys.stderr)

    log = root / ".logs" / ("album-fill-applied.json" if args.apply else "album-fill-dry-run.json")
    log.write_text(
        json.dumps(
            {"plan": clean, "conflicts": conflicts, "skipped": skipped, "errors": errors},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"plan: {log}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
