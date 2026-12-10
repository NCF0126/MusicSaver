#!/usr/bin/env python3
"""Reorganize an existing MusicSaver tree from its ID3 tags.

The first rebuild wrote every converted file as ``Artist/Unknown Album/<Title>.mp3``
because the manifest has no album column, even though the file's TALB tag already
held the real album.  The old 48-character hard cut also left stems such as
``Downtown (feat. Melle Mel, Grandmaster Caz, Kool`` in place of ``Downtown``.

This pass moves/renames files so the tree follows their tags:

* folder 1  the existing artist folder (curated manifest artist, collabs kept);
             only ``Unknown Artist`` falls back to TPE1
* folder 2  TALB (or the current folder when the tag is empty)
* filename  TIT2 cleaned the same way the converter does, word-aware capped at
             60 characters (folders at 48)

Audio and ID3 tags are never modified.  Excluded house tracks are skipped.
Default is a dry run; ``--apply`` performs the moves and writes a JSON log.

    .venv/bin/python scripts/repair_names.py
    .venv/bin/python scripts/repair_names.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.id3 import ID3  # noqa: E402

from engine.dedupe import song_key  # noqa: E402
from engine.text import clean_title, normalize, smart_component  # noqa: E402


def _tag(tags, key: str) -> str:
    frame = tags.get(key)
    if frame is None or not getattr(frame, "text", None):
        return ""
    return str(frame.text[0]).strip()


def read_tags(path: Path) -> dict:
    try:
        tags = ID3(path)
    except Exception:  # noqa: BLE001 - an untagged file is reported, not fatal
        return {}
    return {
        "title": _tag(tags, "TIT2"),
        "artist": _tag(tags, "TPE1"),
        "album": _tag(tags, "TALB"),
    }


def load_exclusions(path: Path | None) -> set[str]:
    keys: set[str] = set()
    if path is None or not path.is_file():
        return keys
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or " - " not in line:
            continue
        artist, title = line.split(" - ", 1)
        keys.add(song_key(artist.strip(), title.strip()))
    return keys


def target_rel(current: Path, root: Path, tags: dict) -> Path:
    rel = current.relative_to(root)
    artist_dir = rel.parts[0]
    album_dir = rel.parts[1]
    title = tags.get("title") or current.stem
    title = clean_title(title) or title
    artist = artist_dir if normalize(artist_dir) != "unknown artist" else (
        tags.get("artist") or "Unknown Artist"
    )
    album = tags.get("album") or album_dir or "Unknown Album"
    return Path(
        smart_component(artist, max_len=48),
        smart_component(album, max_len=48),
        smart_component(title, max_len=60) + ".mp3",
    )


def collect(root: Path, exclusions: set[str]) -> dict:
    moves: list[dict] = []
    skipped_excluded: list[str] = []
    skipped_no_tags: list[str] = []
    for path in sorted(root.rglob("*.mp3")):
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        tags = read_tags(path)
        if not tags.get("title"):
            skipped_no_tags.append(str(rel))
            continue
        keys = {
            song_key(tags.get("artist") or rel.parts[0], tags.get("title") or ""),
            song_key(rel.parts[0], path.stem),
        }
        if keys & exclusions:
            skipped_excluded.append(str(rel))
            continue
        target = target_rel(path, root, tags)
        if target == rel:
            continue
        moves.append(
            {
                "from": str(rel),
                "to": target.as_posix(),
                "artist": tags.get("artist"),
                "album": tags.get("album"),
                "title": tags.get("title"),
            }
        )
    return {
        "moves": moves,
        "skipped_excluded": skipped_excluded,
        "skipped_no_tags": skipped_no_tags,
    }


def mark_conflicts(root: Path, moves: list[dict]) -> list[dict]:
    sources = {m["from"] for m in moves}
    by_target: dict[str, list[dict]] = {}
    for move in moves:
        by_target.setdefault(move["to"], []).append(move)
    for move in moves:
        target = move["to"]
        if len(by_target[target]) > 1:
            move["conflict"] = "another file maps to the same target"
        elif (root / target).exists() and target not in sources:
            move["conflict"] = "target already exists"
    return moves


def apply_moves(root: Path, moves: list[dict]) -> list[str]:
    errors: list[str] = []
    for move in moves:
        if move.get("conflict"):
            continue
        src, dst = root / move["from"], root / move["to"]
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                raise FileExistsError(dst)
            os.rename(src, dst)
        except OSError as exc:  # noqa: BLE001
            errors.append(f"{move['from']} -> {move['to']}: {exc}")
    return errors


def prune_empty_dirs(root: Path) -> int:
    removed = 0
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if not path.is_dir() or path.name.startswith("."):
            continue
        try:
            next(path.iterdir())
        except StopIteration:
            try:
                path.rmdir()
                removed += 1
            except OSError:
                pass
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default="output/library-v2")
    parser.add_argument("--exclude", default="curation_exclude.txt")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--undo", action="store_true", help="reverse a previous --apply")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    if args.undo:
        log = root / ".logs" / "name-repair-applied.json"
        if not log.is_file():
            print(f"no applied log to undo: {log}", file=sys.stderr)
            return 2
        data = json.loads(log.read_text(encoding="utf-8"))
        back = [{"from": m["to"], "to": m["from"]} for m in data["moves"]]
        errors = apply_moves(root, back)
        prune_empty_dirs(root)
        print(f"restored {len(back) - len(errors)} files; errors: {len(errors)}")
        for err in errors:
            print(f"  ERROR {err}", file=sys.stderr)
        return 1 if errors else 0
    exclusions = load_exclusions(Path(args.exclude).resolve() if args.exclude else None)

    data = collect(root, exclusions)
    moves = mark_conflicts(root, data["moves"])
    clean = [m for m in moves if not m.get("conflict")]
    conflicts = [m for m in moves if m.get("conflict")]
    print(f"files to move/rename: {len(clean)}")
    print(f"conflicts (left alone): {len(conflicts)}")
    print(f"excluded house files left alone: {len(data['skipped_excluded'])}")
    print(f"untagged files left alone: {len(data['skipped_no_tags'])}")
    for move in clean[:12]:
        print(f"  {move['from']}\n    -> {move['to']}")
    if len(clean) > 12:
        print(f"  ... {len(clean) - 12} more")
    for move in conflicts:
        print(f"  CONFLICT {move['from']} -> {move['to']}: {move['conflict']}")

    errors: list[str] = []
    if args.apply:
        errors = apply_moves(root, clean)
        pruned = prune_empty_dirs(root)
        print(f"moved: {len(clean) - len(errors)}; empty dirs removed: {pruned}")
        for err in errors:
            print(f"  ERROR {err}", file=sys.stderr)

    log_dir = root / ".logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    suffix = "applied" if args.apply else "dry-run"
    out = log_dir / f"name-repair-{suffix}.json"
    out.write_text(
        json.dumps(
            {
                "root": str(root),
                "moves": clean,
                "conflicts": conflicts,
                "excluded_untouched": data["skipped_excluded"],
                "untagged_untouched": data["skipped_no_tags"],
                "errors": errors,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"plan: {out}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
