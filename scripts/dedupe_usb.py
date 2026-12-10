#!/usr/bin/env python3
"""Remove duplicate songs from a drive and (optionally) refill it with unique ones.

The drive is rebuilt in MusicSaver's conservative layout: ``Disc NN/Artist -
Song.mp3`` with at most 99 files per folder and 700 total entries.  That budget
is an app safety margin, not the unit's published ceiling (the 2010 TSX nav
manual lists 700 folders / 15,000 files; see README).  Files that are already on
the stick are *moved* into place (metadata-only on the same FAT volume), so a
rebuild only writes the songs that are genuinely missing.

    # look only (nothing on the drive is moved or deleted)
    python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --output output

    # delete duplicates, keep the drive at its current size
    python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --apply

    # delete duplicates and top the drive up to the app's 700-entry budget
    python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --output output \\
        --apply --fill --order-file .dedupe/order.txt

The repair work (putting songs parked in ``.dedupe-staging`` back on the drive
and removing stale audio ``.part`` files) happens only with ``--apply``.  A
preview never moves, deletes or copies anything on the device.

While the cross-drive memory switch is on (the default), this write path obeys
the guarantee described in ``README.md`` ("Remembering drives between
sessions"): songs recorded on another, non-cleared drive are not copied here.
Turning the switch off is the app's deliberate escape hatch, so the script then
behaves like the app and fills the drive independently.  After ``--apply`` the
drive's memory record is replaced with what is now physically on the stick.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.dedupe import (  # noqa: E402
    AUDIO_EXTS,
    _COPY_SUFFIX,
    duplicate_groups,
    file_identity,
    iter_audio,
    strip_copy_suffix,
)
from engine.drive_state import DriveMemory, deliverable_keys, drive_key  # noqa: E402
from engine.transfer import (  # noqa: E402
    MAX_FILES,
    MAX_PER_FOLDER,
    _car_name,
    _cleanup_parts,
    drive_song_map,
    unique_car_name,
)
from engine.usb import list_usb_drives  # noqa: E402

STAGING = ".dedupe-staging"


def _scan_keys(root: Path) -> dict:
    """song_key -> path for the audio files currently under *root*."""
    index = {}
    for path in iter_audio(root):
        key, _ = file_identity(path)
        index.setdefault(key, path)
    return index


def _read_order(path: str | None) -> dict:
    """Priority map (song key -> position) from a newline-separated file."""
    if not path:
        return {}
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return {line.strip(): i for i, line in enumerate(lines) if line.strip()}


def _mounted_drive(usb: Path) -> dict | None:
    """The lsblk record for the drive mounted at *usb* (None if unknown)."""
    target = os.path.realpath(usb)
    try:
        drives = list_usb_drives()
    except Exception:  # noqa: BLE001 - drive identity is best effort
        return None
    for drive in drives:
        for part in drive.get("partitions") or []:
            for mount in part.get("mountpoints") or []:
                if mount and os.path.realpath(mount) == target:
                    return drive
    return None


def _candidate_pool(
    output: Path,
    have: dict,
    order: dict,
    limit: int,
    exclude_keys: set | None = None,
) -> tuple[list[tuple[Path, str]], int]:
    """Unique songs from *output* not on the stick yet, best first.

    *exclude_keys* are the songs that must not be delivered to this drive (the
    switch-aware set from other drives); they are never candidates.  Returns
    ``(pool, skipped_elsewhere)``, where the count is the number of distinct
    excluded songs that *output* could otherwise supply.
    """
    skip = set(exclude_keys or ())
    blocked: set[str] = set()
    by_key: dict[str, list[Path]] = {}
    for path in iter_audio(output):
        key, _ = file_identity(path)
        if key in have:
            continue
        if key in skip:
            blocked.add(key)
            continue
        by_key.setdefault(key, []).append(path)

    ranked: list[tuple[tuple, Path, str]] = []
    for key, paths in by_key.items():
        # Prefer the canonical copy (no "(2)"), then the newest, then path order.
        best = min(
            paths,
            key=lambda p: (bool(_COPY_SUFFIX.search(p.stem)), -p.stat().st_mtime, str(p)),
        )
        rank = order.get(key, len(order) + 1_000_000)
        ranked.append(((rank, str(best).casefold()), best, key))
    ranked.sort(key=lambda item: item[0])
    return [(path, key) for _, path, key in ranked[:limit]], len(blocked)


def _recover_staging(usb: Path, staging: Path) -> int:
    """Put songs left behind by an interrupted run back on the drive."""
    if not staging.exists():
        return 0
    rescue = usb / "Disc 01"
    rescue.mkdir(exist_ok=True)
    restored = 0
    for leftover in sorted(staging.iterdir()):
        if not leftover.is_file():
            continue
        name = leftover.name.split(" ", 1)[-1]
        try:
            os.replace(leftover, rescue / name)
            restored += 1
        except OSError:
            continue
    shutil.rmtree(staging, ignore_errors=True)
    return restored


def _clean_names(path: Path, output: Path) -> str:
    name = _car_name(path, output)
    stem, _, ext = name.rpartition(".")
    return f"{strip_copy_suffix(stem)}.{ext}" if ext else strip_copy_suffix(name)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--usb", required=True, help="drive root (e.g. /media/john/ACURA_TSX)")
    ap.add_argument("--output", default=str(PROJECT_ROOT / "output"), help="converted output tree")
    ap.add_argument("--max", type=int, default=MAX_FILES, help="target file count (700)")
    ap.add_argument("--per-folder", type=int, default=MAX_PER_FOLDER, help="max files per Disc folder")
    ap.add_argument("--fill", action="store_true", help="top the drive up to --max unique songs")
    ap.add_argument("--apply", action="store_true", help="actually delete/move/copy (default: dry run)")
    ap.add_argument("--order-file", default="", help="song keys in playlist order, one per line")
    ap.add_argument("--manifest", default="", help="write a JSON record of every action here")
    args = ap.parse_args(argv)

    usb = Path(args.usb)
    if not usb.is_dir():
        print(f"not a directory: {usb}", file=sys.stderr)
        return 2
    output = Path(args.output)
    staging = usb / STAGING

    # Drive memory: the same records the app uses.  While the memory switch is
    # on, songs recorded on another, non-cleared drive never enter the candidate
    # pool; with the switch off this matches the app's deliberate escape hatch.
    memory = DriveMemory()
    drive = _mounted_drive(usb)
    key_for_this_drive = drive_key(drive, str(usb))
    # `deliverable_keys` honours the memory switch: empty set when the user has
    # turned cross-drive exclusion off, exactly like the app's own write paths.
    other_drive_keys = deliverable_keys(memory, key_for_this_drive)

    record: dict = {"usb": str(usb), "deleted": [], "moved": [], "copied": [], "kept": []}

    # 1+2. Repairs happen only when applying.  A preview ("dry run — pass
    # --apply to make changes") must not move or delete anything on the device.
    if args.apply:
        # Repair an interrupted rebuild before looking at the drive.
        restored = _recover_staging(usb, staging)
        if restored:
            print(f"recovered {restored} staged file(s) from an interrupted run")
        # Drop half-written audio copies left by an interrupted copy.
        _cleanup_parts(usb)

    # 3. Find and remove repeated songs.
    groups = duplicate_groups(usb)
    extras = [p for group in groups for p in group.extras]
    print(f"scanned {usb}")
    print(f"  duplicate songs : {len(groups)}")
    print(f"  extra copies    : {len(extras)}")
    record["duplicates"] = len(extras)
    if extras and args.apply:
        for path in extras:
            try:
                path.unlink()
                record["deleted"].append(str(path))
            except OSError as exc:
                record.setdefault("errors", []).append(f"delete {path}: {exc}")

    have = _scan_keys(usb)
    print(f"  unique songs    : {len(have)}")

    order = _read_order(args.order_file)
    new_songs: list[tuple[Path, str]] = []
    skipped_elsewhere = 0
    if args.fill and args.max > len(have):
        need = args.max - len(have)
        new_songs, skipped_elsewhere = _candidate_pool(
            output, have, order, need, other_drive_keys
        )
        print(f"  to add          : {len(new_songs)} (target {args.max})")
        print(f"  skipped elsewhere: {skipped_elsewhere} (recorded on another drive)")
    record["skipped_elsewhere"] = skipped_elsewhere

    if not args.apply:
        print("\ndry run — pass --apply to make changes")
        for path, _ in new_songs[:10]:
            print(f"   + {path}")
        return 0

    # 4. Rebuild the layout: stage what is on the drive, then place everything.
    staging.mkdir(exist_ok=True)

    plan: list[dict] = []
    for key, path in sorted(have.items(), key=lambda item: str(item[1])):
        plan.append({"key": key, "name": path.name, "origin": "usb", "src": path})
    for path, key in new_songs:
        plan.append({"key": key, "name": _clean_names(path, output), "origin": "output", "src": path})
    plan.sort(key=lambda item: (order.get(item["key"], 10**9), item["name"].casefold()))

    for i, item in enumerate(plan):
        if item["origin"] != "usb":
            continue
        staged = staging / f"{i:05d} {item['name']}"
        try:
            os.replace(item["src"], staged)
            item["src"] = staged
        except OSError as exc:
            record.setdefault("errors", []).append(f"stage {item['src']}: {exc}")
            item["src"] = None

    used: set = set()
    placed: set = set()
    total = 0
    for index, item in enumerate(plan, start=1):
        if item["src"] is None:
            continue
        disc = (index - 1) // args.per_folder + 1
        dest = usb / f"Disc {disc:02d}" / unique_car_name(item["name"], used)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if item["origin"] == "usb":
                os.replace(item["src"], dest)
                record["moved"].append({"src": str(item["src"]), "dest": str(dest)})
            else:
                tmp = dest.with_name(dest.name + ".part")
                with open(item["src"], "rb") as fsrc, open(tmp, "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst, length=1024 * 1024)
                    fdst.flush()
                    os.fsync(fdst.fileno())
                os.replace(tmp, dest)
                record["copied"].append({"src": str(item["src"]), "dest": str(dest)})
            placed.add(str(dest))
            record["kept"].append(str(dest))
            total += 1
        except OSError as exc:
            record.setdefault("errors", []).append(f"place {item['src']} -> {dest}: {exc}")

    shutil.rmtree(staging, ignore_errors=True)

    # 5. Anything still in a Disc folder that is not part of the plan is junk.
    for folder in sorted(usb.glob("Disc *")):
        if not folder.is_dir():
            continue
        for leftover in folder.iterdir():
            if (
                leftover.is_file()
                and leftover.suffix.lower() in AUDIO_EXTS
                and str(leftover) not in placed
            ):
                try:
                    leftover.unlink()
                    record["deleted"].append(str(leftover))
                except OSError as exc:
                    record.setdefault("errors", []).append(f"clean {leftover}: {exc}")
        if not any(folder.iterdir()):
            folder.rmdir()

    record["total"] = total
    print(f"\nplaced {total} files ({len(record['moved'])} moved, {len(record['copied'])} copied)")
    if record.get("errors"):
        print(f"errors: {len(record['errors'])}", file=sys.stderr)
        for line in record["errors"][:10]:
            print("  " + line, file=sys.stderr)

    # 6. Keep the drive memory truthful: the record now reflects exactly what is
    #    physically on this stick.
    try:
        memory.record_drive(drive, str(usb))
        on_drive = drive_song_map(usb)
        memory.replace_songs(key_for_this_drive, on_drive)
        record["recorded_songs"] = len(on_drive)
        print(f"remembered {len(on_drive)} song(s) on this drive")
    except Exception as exc:  # noqa: BLE001 - memory must never break the clean-up
        record.setdefault("errors", []).append(f"record drive: {exc}")
        print(f"could not update drive memory: {exc}", file=sys.stderr)

    if args.manifest:
        Path(args.manifest).write_text(json.dumps(record, indent=2), encoding="utf-8")
        print(f"manifest: {args.manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
