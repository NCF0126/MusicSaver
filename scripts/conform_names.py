#!/usr/bin/env python
"""Rewrite library tags and paths to match the user's own playlist.

The pipeline enriches every track with Deezer metadata, so a file's TIT2/TPE1
and therefore its folder and filename use Deezer's stylisation ("All The Small
Things", "Big Baby Tape" without the & kizaru credit).  The playlist CSV is the
source of truth the user curates, so this script maps each existing MP3 back to
its playlist row and rewrites the tag triple (and the path derived from it).

Mapping
-------
1. Match the file's current TIT2/TPE1 against the curated manifest.
2. Files not in the manifest (old playlist leftovers) are matched against the
   full playlist CSV.
3. Titles censored in the playlist ("F*****g Your Culture") keep the current,
   readable catalogue title when it is the same word with the letters filled
   in, so the on-disk name does not degrade to "F g Your Culture".

Album handling
--------------
By default the album tag (and its folder) is preserved: the catalogue album is
usually the original release, which is better than the compilation the user
happened to save the song from.  ``--albums`` instead forces the playlist album
for every matched row.

    .venv/bin/python scripts/conform_names.py            # dry run
    .venv/bin/python scripts/conform_names.py --apply
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.id3 import ID3, TALB, TIT2, TPE1  # noqa: E402

from engine.enrich import primary_artist, take_kind  # noqa: E402
from engine.text import clean_title, normalize, smart_component

ROOT_DEFAULT = "output/library-v2"
MANIFEST_DEFAULT = "/home/john/spotdl/manifest_final.txt"
PLAYLIST_DEFAULT = "/home/john/spotdl/my_playlist.csv"

_CENSORED = re.compile(r"\*{2,}")
_PAREN = re.compile(r"\s*[\(\[]")
# Labels that describe the same studio recording: they must not make a match
# look like a different take ("Original Mix", "Radio Edit", "Remastered").
_NEUTRAL_SEGMENT = re.compile(
    r"[\(\[]\s*[^\)\]]*(?:remaster|original\s+mix|radio\s+edit"
    r"|single\s+version|album\s+version|explicit|clean|censored|mono"
    r"|stereo)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)


class Row:
    __slots__ = ("artist", "title", "album", "norm", "base")

    def __init__(self, artist: str, title: str, album: str = ""):
        self.artist = artist
        self.title = title
        self.album = album
        self.norm = normalize(clean_title(title) or title)
        self.base = normalize(_PAREN.split(clean_title(title) or title)[0])


def read_manifest(path: Path) -> list[Row]:
    rows: list[Row] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or " - " not in line:
            continue
        artist, title = line.split(" - ", 1)
        key = f"{artist}\x00{title}"
        if key in seen:
            continue
        seen.add(key)
        rows.append(Row(artist.strip(), title.strip()))
    return rows


def read_playlist(path: Path) -> tuple[list[Row], dict[tuple[str, str], Row]]:
    rows: list[Row] = []
    exact: dict[tuple[str, str], Row] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for record in csv.DictReader(handle):
            artist = (record.get("artist") or "").strip()
            title = (record.get("name") or "").strip()
            album = (record.get("album") or "").strip()
            if not artist or not title:
                continue
            row = Row(artist, title, album)
            rows.append(row)
            exact.setdefault((artist, title), row)
    return rows, exact


def _censored_matches(pattern: str, title: str) -> bool:
    """True when ``pattern`` ("F*****g Your Culture") spells ``title``."""
    parts = _CENSORED.split(pattern)
    if len(parts) != 2:
        return False
    prefix, suffix = normalize(parts[0]), normalize(parts[1])
    candidate = normalize(title)
    return candidate.startswith(prefix) and candidate.endswith(suffix)


def _take(text: str) -> str:
    """Take label, ignoring packaging-only qualifiers ("Remastered", ...)."""
    return take_kind(_NEUTRAL_SEGMENT.sub("", text))


def _artist_ok(want: str, tag_artist: str, folder: str) -> bool:
    """Loose artist guard: playlist credits usually extend catalogue ones."""
    wanted = normalize(want)
    wanted_primary = normalize(primary_artist(want))
    for candidate in (tag_artist, folder):
        if not candidate:
            continue
        current = normalize(candidate)
        if wanted == current or wanted_primary == normalize(primary_artist(candidate)):
            return True
        wanted_tokens = set(wanted.split())
        current_tokens = set(current.split())
        if wanted_tokens and current_tokens:
            if wanted_tokens <= current_tokens or current_tokens <= wanted_tokens:
                return True
    return False


def match_row(
    pool: list[Row],
    title: str,
    tag_artist: str,
    folder: str,
    file_take: str = "",
) -> tuple[Row | None, tuple[int, float, float]]:
    """Return the best row and a ``(tier, full, base)`` confidence tuple.

    Tiers: 3 = identical cleaned title, 2 = identical base title (before any
    parenthetical), 1 = playlist-censored spelling, 0 = plain fuzzy title.
    Artist compatibility is a hard filter.
    """
    cleaned = clean_title(title) or title
    wanted = normalize(cleaned)
    wanted_base = normalize(_PAREN.split(cleaned)[0])
    best: Row | None = None
    best_key = (-1, 0.0, 0.0)
    for row in pool:
        if _take(row.title) != file_take:
            continue
        if not _artist_ok(row.artist, tag_artist, folder):
            continue
        full = SequenceMatcher(None, wanted, row.norm).ratio()
        base = SequenceMatcher(None, wanted_base, row.base).ratio()
        if wanted == row.norm:
            tier = 3
        elif base >= 0.995:
            tier = 2
        elif _censored_matches(row.title, title):
            tier = 1
        elif full >= 0.85:
            tier = 0
        else:
            continue
        key = (tier, full, base)
        if key > best_key:
            best, best_key = row, key
    return best, best_key


def plan(root: Path, manifest: Path, playlist: Path, force_albums: bool) -> dict:
    manifest_rows = read_manifest(manifest)
    playlist_rows, playlist_exact = read_playlist(playlist)
    for row in manifest_rows:
        exact = playlist_exact.get((row.artist, row.title))
        if exact:
            row.album = exact.album

    items: list[dict] = []
    stats = Counter()
    for path in sorted(root.rglob("*.mp3")):
        rel = path.relative_to(root)
        try:
            tags = ID3(path)
        except Exception as exc:  # pragma: no cover - corrupt file guard
            stats["untagged"] += 1
            continue
        title = str(tags.get("TIT2").text[0]) if tags.get("TIT2") else ""
        tag_artist = str(tags.get("TPE1").text[0]) if tags.get("TPE1") else ""
        album = str(tags.get("TALB").text[0]) if tags.get("TALB") else ""
        folder_artist = rel.parts[0] if len(rel.parts) > 1 else ""

        file_take = _take(title or path.stem)
        # Only rows describing the same take (studio/live/remix/instrumental)
        # may be used: pasting a studio name onto a live recording is the worst
        # kind of rename.  The playlist is the fallback for files that are not
        # part of the curated manifest.
        row, key = match_row(
            manifest_rows, title or path.stem, tag_artist, folder_artist, file_take
        )
        source = "manifest"
        if row is None:
            row, key = match_row(
                playlist_rows, title or path.stem, tag_artist, folder_artist, file_take
            )
            source = "playlist"
        if row is None:
            stats["unmatched"] += 1
            items.append({"status": "unmatched", "path": rel.as_posix(), "title": title,
                          "artist": tag_artist, "take": file_take})
            continue

        stats[f"matched_{source}"] += 1
        new_title = row.title
        # Keep the readable, uncensored catalogue spelling (playlist has asterisks).
        if _CENSORED.search(row.title) and _censored_matches(row.title, title):
            new_title = title
        new_artist = row.artist
        new_album = row.album if (force_albums and row.album) else album
        if not new_album:
            new_album = "Unknown Album"

        new_rel = (
            Path(smart_component(new_artist, 48))
            / smart_component(new_album, 48)
            / f"{smart_component(new_title, 60)}.mp3"
        )
        changed_tags = (
            new_title != title or new_artist != tag_artist or new_album != album
        )
        changed_path = new_rel.as_posix() != rel.as_posix()
        item = {
            "status": "change" if (changed_tags or changed_path) else "unchanged",
            "path": rel.as_posix(),
            "new_path": new_rel.as_posix(),
            "title": title,
            "artist": tag_artist,
            "album": album,
            "new_title": new_title,
            "new_artist": new_artist,
            "new_album": new_album,
            "tier": key[0],
            "source": source,
            "changed_tags": changed_tags,
            "changed_path": changed_path,
        }
        items.append(item)

    # Collisions: two source files mapping to one target (duplicates), or a
    # target that already exists on disk outside the plan.
    sources = {item["path"] for item in items if item["status"] == "change"}
    targets: Counter = Counter(
        item["new_path"] for item in items if item["status"] == "change"
    )
    planned_targets = set(targets)
    for item in items:
        if item["status"] != "change":
            continue
        target = item["new_path"]
        if targets[target] > 1:
            item["status"] = "conflict"
            item["reason"] = "another source file maps to this target"
            stats["conflict"] += 1
            continue
        if target in sources and target != item["path"]:
            item["status"] = "conflict"
            item["reason"] = "target is another file being moved"
            stats["conflict"] += 1
            continue
        absolute = root / target
        if absolute.exists() and target != item["path"] and target not in planned_targets:
            item["status"] = "conflict"
            item["reason"] = "target exists on disk"
            stats["conflict"] += 1
            continue

    changes = [item for item in items if item["status"] == "change"]
    stats["files"] = len(items)
    stats["changes"] = len(changes)
    stats["tag_only"] = sum(1 for i in changes if not i["changed_path"])
    stats["path_moves"] = sum(1 for i in changes if i["changed_path"])
    return {"stats": dict(stats), "items": items}


def _write_tags(path: Path, item: dict) -> None:
    tags = ID3(path)
    for frame, value in (("TIT2", item["new_title"]), ("TPE1", item["new_artist"])):
        tags.delall(frame)
        tags.add((TIT2 if frame == "TIT2" else TPE1)(encoding=3, text=[value]))
    if item["new_album"] != item["album"]:
        tags.delall("TALB")
        tags.add(TALB(encoding=3, text=[item["new_album"]]))
    tags.save(path, v1=2, v2_version=3)


def _prune_empty(root: Path) -> int:
    removed = 0
    for directory in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        try:
            directory.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


def apply_plan(result: dict, root: Path, suffix: str) -> dict:
    changes = [item for item in result["items"] if item["status"] == "change"]
    # Tag first: a failed move leaves a correctly tagged file in the old spot.
    for item in changes:
        path = root / item["path"]
        if item["changed_tags"]:
            _write_tags(path, item)
    moved = 0
    errors: list[str] = []
    for item in changes:
        source = root / item["path"]
        target = root / item["new_path"]
        if source == target:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise FileExistsError(str(target))
            source.rename(target)
            moved += 1
        except OSError as exc:
            errors.append(f"{item['path']} -> {item['new_path']}: {exc}")
    pruned = _prune_empty(root)
    payload = {"stats": result["stats"], "moved": moved, "pruned_dirs": pruned,
               "errors": errors, "items": result["items"]}
    log = root / ".logs" / f"name-conform-{suffix}.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=ROOT_DEFAULT)
    parser.add_argument("--manifest", default=MANIFEST_DEFAULT)
    parser.add_argument("--playlist", default=PLAYLIST_DEFAULT)
    parser.add_argument("--albums", action="store_true",
                        help="also rewrite the album tag/folder from the playlist")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        parser.error(f"library root not found: {root}")
    result = plan(root, Path(args.manifest), Path(args.playlist), args.albums)
    stats = result["stats"]
    print("stats:", json.dumps(stats, sort_keys=True))

    changes = [item for item in result["items"] if item["status"] == "change"]
    for item in changes[:40]:
        print(f"  {item['path']}\n    -> {item['new_path']}"
              f"  [tier {item['tier']}, {item['source']}]")
    if len(changes) > 40:
        print(f"  ... {len(changes) - 40} more")

    for item in result["items"]:
        if item["status"] == "conflict":
            print(f"  CONFLICT {item['path']} -> {item['new_path']}: {item['reason']}")
        elif item["status"] == "unmatched":
            print(f"  UNMATCHED {item['path']}  ({item['artist']} - {item['title']})")

    if not args.apply:
        print("dry run; pass --apply to rewrite tags and move files")
        return 0

    suffix = time.strftime("%Y%m%d-%H%M%S")
    payload = apply_plan(result, root, suffix + ("-albums" if args.albums else ""))
    print(f"applied: moved {payload['moved']}, pruned {payload['pruned_dirs']} dirs,"
          f" errors {len(payload['errors'])}")
    print(f"log: {root / '.logs' / ('name-conform-' + suffix + '.json')}")
    for error in payload["errors"][:10]:
        print("  ERROR:", error)
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
