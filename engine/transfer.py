"""Copy converted audio from the local output tree to the USB drive.

Writes are deliberately sequential (one file at a time) and fsynced before the
next file starts: cheap USB flash drives choke when several writes are in flight
at once, which shows up as stalls or corrupt files on the car head unit.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple, Union

from .dedupe import (
    SongIndex,
    apply_dedupe,
    canonical_files,
    file_identity,
    iter_audio,
    plan_dedupe,
    strip_copy_suffix,
)

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wma", ".flac", ".ogg", ".opus", ".wav"}

# Small pause between files so the flash controller can flush its write cache.
SETTLE_SECONDS = 0.05

# One USB writer at a time, even if a job and a manual transfer overlap.
_WRITE_LOCK = threading.Lock()

# MusicSaver's conservative USB layout budget, not the car's published ceiling.
# The 2010 TSX nav manual for this CU2 unit lists up to 700 folders or 15,000
# files; the app deliberately stays within 700 total entries, 255 folders and 99
# songs per Disc NN folder so cheap flash and the head unit's indexer stay
# comfortable. See README "Manual limit vs. app budget".
MAX_FILES = 700
MAX_FOLDERS = 255
MAX_PER_FOLDER = 99

# Where an interrupted rebuild parks songs while it reshuffles folders.
STAGING_DIR = ".dedupe-staging"


def is_audio(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in AUDIO_EXTS


def output_files(output_root: str | Path) -> List[Path]:
    """Audio files under output_root, sorted for deterministic sequential copies."""
    root = Path(output_root)
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if is_audio(p))


def relative_dest(src: str | Path, output_root: str | Path, usb_root: str | Path) -> Path:
    """Mirror the output tree's relative path onto the USB root."""
    rel = Path(src).resolve().relative_to(Path(output_root).resolve())
    return Path(usb_root) / rel


def _copy_file(src: str | Path, dest: str | Path, settle_seconds: float = SETTLE_SECONDS) -> None:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    # Serialize all USB writes: the job's per-track copy and a manual transfer
    # must never write to the stick at the same time.
    with _WRITE_LOCK:
        with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst, length=1024 * 1024)
            fdst.flush()
            os.fsync(fdst.fileno())
        os.replace(tmp, dest)
        if settle_seconds:
            time.sleep(settle_seconds)


def copy_one(
    src: str | Path,
    output_root: str | Path,
    usb_root: str | Path,
    settle_seconds: float = SETTLE_SECONDS,
) -> Path:
    """Copy one file to the USB, mirroring its path under output_root."""
    dest = relative_dest(src, output_root, usb_root)
    _copy_file(src, dest, settle_seconds)
    return dest


def _dedupe_drive(usb_root: str | Path) -> int:
    """Delete extra copies of the same song already on the drive.

    Every write path calls this first, so a drive can never keep the *old*
    duplicates (music-video rip next to the official audio, artist tree next to
    ``Disc NN``) while new songs are appended to it.  Only audio files are
    touched and one canonical copy per song always survives.
    """
    try:
        report = plan_dedupe(usb_root)
    except Exception:  # noqa: BLE001 - an unreadable file must not block the copy
        return 0
    if not report.remove:
        return 0
    return apply_dedupe(report)


def _cleanup_parts(usb_root: str | Path) -> None:
    """Delete stale audio ``.part`` files left by an interrupted copy.

    Only copies this module made are removed: the name before ``.part`` must
    itself end in an audio extension (``song.mp3.part``).  Anything else — an
    editor backup, another tool's temp file — is left untouched.
    """
    try:
        for part in Path(usb_root).rglob("*.part"):
            if Path(part.stem).suffix.lower() not in AUDIO_EXTS:
                continue
            try:
                part.unlink()
            except OSError:
                pass
    except OSError:
        pass


def capacity_report(root: str | Path) -> dict:
    """Count audio files/folders against the Acura USB limits."""
    files = output_files(root)
    per_folder: dict = {}
    for path in files:
        key = str(path.parent)
        per_folder[key] = per_folder.get(key, 0) + 1
    max_per = max(per_folder.values()) if per_folder else 0
    violations: List[str] = []
    if len(files) > MAX_FILES:
        violations.append(f"{len(files)} files (max {MAX_FILES})")
    if len(per_folder) > MAX_FOLDERS:
        violations.append(f"{len(per_folder)} folders (max {MAX_FOLDERS})")
    if max_per > MAX_PER_FOLDER:
        violations.append(f"{max_per} files in one folder (max {MAX_PER_FOLDER})")
    return {
        "files": len(files),
        "folders": len(per_folder),
        "max_per_folder": max_per,
        "limits": {"files": MAX_FILES, "folders": MAX_FOLDERS, "per_folder": MAX_PER_FOLDER},
        "violations": violations,
    }


def iter_transfer(
    output_root: str | Path,
    usb_root: str | Path,
    exclude_keys: Optional[Iterable[str]] = None,
) -> Iterator[dict]:
    """Yield one event per audio file while copying them sequentially.

    *exclude_keys* are song keys that live on another (non-cleared) drive: those
    files are reported as ``excluded`` and never copied, so the mirror layout
    cannot put the same song on two sticks.
    """
    _cleanup_parts(usb_root)
    files = output_files(output_root)
    total = len(files)
    skip_elsewhere = set(exclude_keys or ())
    copied = skipped = excluded = 0
    errors: List[str] = []
    for index, src in enumerate(files, start=1):
        if skip_elsewhere:
            try:
                key, _ = file_identity(src)
            except OSError:
                key = None
            if key is not None and key in skip_elsewhere:
                excluded += 1
                yield {
                    "type": "file",
                    "index": index,
                    "total": total,
                    "name": src.name,
                    "status": "excluded",
                    "copied": copied,
                    "skipped": skipped,
                    "excluded": excluded,
                }
                continue
        dest = relative_dest(src, output_root, usb_root)
        if dest.exists() and dest.stat().st_size == src.stat().st_size:
            skipped += 1
            yield {
                "type": "file",
                "index": index,
                "total": total,
                "name": src.name,
                "status": "skipped",
                "copied": copied,
                "skipped": skipped,
            }
            continue
        try:
            copy_one(src, output_root, usb_root)
            copied += 1
            yield {
                "type": "file",
                "index": index,
                "total": total,
                "name": src.name,
                "status": "copied",
                "copied": copied,
                "skipped": skipped,
            }
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the sweep
            errors.append(f"{src.name}: {exc}")
            yield {
                "type": "file",
                "index": index,
                "total": total,
                "name": src.name,
                "status": "error",
                "error": str(exc),
                "copied": copied,
                "skipped": skipped,
            }
    yield {
        "type": "done",
        "total": total,
        "copied": copied,
        "skipped": skipped,
        "excluded": excluded,
        "skipped_elsewhere": len(skip_elsewhere),
        "errors": errors,
    }


def _car_name(src: Path, output_root: Path) -> str:
    """`Artist - file.ext` for the flat car layout (reduces name collisions)."""
    try:
        rel = src.resolve().relative_to(output_root.resolve())
    except ValueError:
        return src.name
    if len(rel.parts) >= 3:
        return f"{rel.parts[0]} - {src.name}"
    return src.name


def unique_car_name(name: str, used: set) -> str:
    """Case-insensitive uniqueness: the car's FAT32 volume folds names."""
    stem, suffix = os.path.splitext(name)
    candidate = name
    n = 2
    while candidate.casefold() in used:
        candidate = f"{stem} ({n}){suffix}"
        n += 1
    used.add(candidate.casefold())
    return candidate


def _car_candidates(
    root: Path, dedupe: bool, exclude_keys: Optional[Iterable[str]] = None
) -> Tuple[List[Path], int, int, int]:
    """(copy candidates, audio file count, duplicate count, excluded count).

    One canonical copy per song when *dedupe* is on.  Songs in *exclude_keys*
    are dropped *before* the file cap is applied, so they do not burn a slot:
    a drive that skips another drive's songs still fits its full share.
    """
    all_files = output_files(root)
    canonical = canonical_files(root) if dedupe else all_files
    duplicated = len(all_files) - len(canonical) if dedupe else 0
    skip = set(exclude_keys or ())
    if not skip:
        return canonical, len(all_files), duplicated, 0
    candidates: List[Path] = []
    excluded = 0
    for path in canonical:
        try:
            key, _ = file_identity(path)
        except OSError:
            candidates.append(path)
            continue
        if key in skip:
            excluded += 1
        else:
            candidates.append(path)
    return candidates, len(all_files), duplicated, excluded


def _car_plan_from_files(
    root: Path,
    usb_root: str | Path,
    files: List[Path],
    max_files: int,
    max_per_folder: int,
) -> List[Tuple[Path, Path]]:
    used: set = set()
    plan: List[Tuple[Path, Path]] = []
    for index, src in enumerate(files[:max_files], start=1):
        disc = (index - 1) // max_per_folder + 1
        name = unique_car_name(_car_name(src, root), used)
        plan.append((src, Path(usb_root) / f"Disc {disc:02d}" / name))
    return plan


def plan_car_layout(
    output_root: str | Path,
    usb_root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    dedupe: bool = True,
    exclude_keys: Optional[Iterable[str]] = None,
) -> List[Tuple[Path, Path]]:
    """Work out the full ``(source, destination)`` list for the Disc layout.

    With *dedupe* on, only one file per song is planned (the canonical copy), so
    the 700-entry budget counts songs rather than repeated copies of the same song.
    *exclude_keys* are songs that already live on another non-cleared drive;
    they are left out of the plan (and out of the cap) entirely.
    """
    root = Path(output_root)
    files, _, _, _ = _car_candidates(root, dedupe, exclude_keys)
    return _car_plan_from_files(root, usb_root, files, max_files, max_per_folder)


# ---------------------------------------------------------------------------
# Top-up ("fill"): add songs the drive does not have yet, never past the cap.
# ---------------------------------------------------------------------------


@dataclass
class FillItem:
    """One song planned for the drive."""

    key: str
    src: Path
    dest: Path
    name: str


def _staged_count(root: Path) -> int:
    staging = root / STAGING_DIR
    if not staging.is_dir():
        return 0
    return sum(1 for p in staging.rglob("*") if p.is_file())


def recover_staged(usb_root: str | Path) -> int:
    """Put songs parked by an interrupted rebuild back onto the drive."""
    root = Path(usb_root)
    staging = root / STAGING_DIR
    if not staging.is_dir():
        return 0
    rescue = root / "Disc 01"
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
    try:
        staging.rmdir()
    except OSError:
        pass
    return restored


def write_capacity(
    root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    max_folders: int = MAX_FOLDERS,
) -> dict:
    """How many more songs fit under MusicSaver's conservative entry budget.

    The app counts every directory entry against its 700-entry budget: the
    songs, the wallpapers, *and* the folders.  That is much stricter than the
    2010 TSX nav manual's USB ceiling (700 folders or 15,000 files) and keeps
    the numbers stable whether or not the head unit counts folders.
    """
    root = Path(root)
    present = iter_audio(root)
    songs = len(present)
    other = other_file_count(root)
    per_folder: Dict[Path, int] = {}
    for path in present:
        per_folder[path.parent] = per_folder.get(path.parent, 0) + 1
    folders = len(per_folder)
    slots = sum(max(0, max_per_folder - n) for n in per_folder.values())

    entries = songs + other + folders
    additional = 0
    open_folders = folders
    while entries < max_files:
        if slots > 0:
            slots -= 1
            entries += 1
            additional += 1
        elif open_folders < max_folders and entries + 2 <= max_files:
            open_folders += 1
            entries += 1  # the folder's own entry
            slots = max_per_folder  # and it can hold a full set of songs
        else:
            break
    return {
        "songs": songs,
        "other_files": other,
        "folders": folders,
        # Folder count the drive will have once it is full, so the UI can show
        # that adding songs keeps creating folders.
        "folders_when_full": open_folders,
        "entries": songs + other + folders,
        "song_capacity": songs + additional,
        "remaining": additional,
        "max_files": max_files,
    }


def drive_capacity(
    root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    max_folders: int = MAX_FOLDERS,
) -> dict:
    """How full a drive is, in the terms the head unit cares about."""
    root = Path(root)
    files = iter_audio(root)
    space = write_capacity(root, max_files, max_per_folder, max_folders)
    other = space["other_files"]
    song_capacity = space["song_capacity"]
    per_folder: dict = {}
    for path in files:
        per_folder[path.parent] = per_folder.get(path.parent, 0) + 1
    maximum = max(per_folder.values()) if per_folder else 0
    violations: List[str] = []
    if space["entries"] > max_files:
        violations.append(f"{space['entries']} entries (max {max_files})")
    if len(per_folder) > max_folders:
        violations.append(f"{len(per_folder)} folders (max {max_folders})")
    if maximum > max_per_folder:
        violations.append(f"{maximum} files in one folder (max {max_per_folder})")
    return {
        "root": str(root),
        "files": len(files),
        "other_files": other,
        "entries": space["entries"],
        "song_capacity": song_capacity,
        "remaining": space["remaining"],
        "folders": len(per_folder),
        "folders_when_full": space["folders_when_full"],
        "max_per_folder": maximum,
        "staged": _staged_count(root),
        "full": space["remaining"] <= 0,
        "limits": {"files": max_files, "folders": max_folders, "per_folder": max_per_folder},
        "violations": violations,
    }


def other_file_count(root: str | Path) -> int:
    """Non-audio files on the drive (wallpaper pictures, notes, stray files).

    They still occupy directory entries, so the 700-entry budget has to account
    for them — otherwise a stick with car wallpapers silently ends up over it.
    """
    root = Path(root)
    if not root.is_dir():
        return 0
    count = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if not is_audio(path):
            count += 1
    return count


def drive_song_map(root: str | Path) -> Dict[str, str]:
    """song key -> file name for every audio file currently on the drive."""
    songs: Dict[str, str] = {}
    for path in iter_audio(root):
        key, _ = file_identity(path)
        songs.setdefault(key, path.name)
    return songs


# Label used when the caller has song keys but no record of which drive owns them.
UNKNOWN_OWNER = "unknown drive"


def plan_cross_dedup(
    root: str | Path,
    other_keys: Union[Mapping[str, str], Iterable[str], None] = None,
    labels: Optional[Mapping[str, str]] = None,
) -> dict:
    """Find audio on *root* whose song also lives on another drive.

    *other_keys* is normally the mapping returned by
    :meth:`engine.drive_state.DriveMemory.songs_on_other_drives` (``song key ->
    drive label``).  A plain iterable of song keys is accepted too; *labels* then
    supplies the ``song key -> drive label`` mapping for the report's ``owners``.

    Nothing is deleted here: the returned plan is::

        {files, duplicates, groups, remove: [paths], owners: {label: count}}

    ``files`` counts the audio files scanned, ``duplicates`` the files to remove,
    ``groups`` the distinct songs that also live on another drive, and ``owners``
    the number of matching files attributed to each other-drive label.  Only
    audio files are considered (non-audio files are never touched).
    """
    root = Path(root)
    if isinstance(other_keys, Mapping):
        owners_by_key: Dict[str, str] = {
            str(key): str(label or "") for key, label in other_keys.items()
        }
    else:
        owners_by_key = {str(key): "" for key in (other_keys or ())}
    if labels:
        for key, label in labels.items():
            key = str(key)
            if key in owners_by_key and not owners_by_key[key]:
                owners_by_key[key] = str(label or "")

    files = iter_audio(root)
    remove: List[Path] = []
    matched: set = set()
    owners: Dict[str, int] = {}
    for path in files:
        try:
            key, _ = file_identity(path)
        except OSError:
            continue
        if key not in owners_by_key:
            continue
        matched.add(key)
        remove.append(path)
        label = owners_by_key.get(key) or UNKNOWN_OWNER
        owners[label] = owners.get(label, 0) + 1

    return {
        "files": len(files),
        "duplicates": len(remove),
        "groups": len(matched),
        "remove": [str(path) for path in remove],
        "owners": owners,
    }


def _disc_folders(root: Path) -> List[Path]:
    return sorted(
        (p for p in root.glob("Disc *") if p.is_dir()),
        key=lambda p: p.name.casefold(),
    )


def _disc_number(name: str) -> Optional[int]:
    digits = "".join(ch for ch in name if ch.isdigit())
    return int(digits) if digits else None


def _car_file_name(src: Path, output_root: Path, used: set) -> str:
    """`Artist - Title.mp3`, without a stale `(2)` marker, unique on the volume."""
    base = _car_name(src, output_root)
    stem, suffix = os.path.splitext(base)
    return unique_car_name(f"{strip_copy_suffix(stem)}{suffix}", used)


def plan_fill(
    output_root: str | Path,
    usb_root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    max_folders: int = MAX_FOLDERS,
    order: str = "newest",
    exclude_keys: Optional[Set[str]] = None,
) -> List[FillItem]:
    """Songs from *output_root* that the drive does not have yet, within the cap.

    ``order="newest"`` takes the most recently converted songs first; ``"path"``
    walks the library alphabetically.  The plan is capped so that
    ``existing + len(plan) <= max_files`` and no folder exceeds ``max_per_folder``.

    *exclude_keys* is the persistent-memory hook: song keys already delivered to
    another drive are skipped, so a playlist can be split across several sticks.
    """
    usb = Path(usb_root)
    existing = iter_audio(usb)
    remaining = write_capacity(usb, max_files, max_per_folder, max_folders)["remaining"]
    if remaining <= 0:
        return []

    skip_elsewhere = set(exclude_keys or ())
    existing_keys: set = set()
    used_names: set = set()
    for path in existing:
        key, _ = file_identity(path)
        existing_keys.add(key)
        used_names.add(path.name.casefold())

    # One canonical file per song the drive does not already hold.
    seen: set = set()
    candidates: List[Tuple[str, Path]] = []
    for path in canonical_files(output_root):
        key, _ = file_identity(path)
        if key in existing_keys or key in skip_elsewhere or key in seen:
            continue
        seen.add(key)
        candidates.append((key, path))

    if order == "path":
        candidates.sort(key=lambda item: str(item[1]).casefold())
    else:
        def _mtime(item: Tuple[str, Path]) -> float:
            try:
                return item[1].stat().st_mtime
            except OSError:
                return 0.0

        candidates.sort(key=lambda item: (-_mtime(item), str(item[1]).casefold()))
    candidates = candidates[:remaining]
    if not candidates:
        return []

    # Free space per existing Disc folder; create more only when they are full.
    discs = _disc_folders(usb)
    numbers = [_disc_number(d.name) for d in discs]
    next_number = (max(n for n in numbers if n is not None) if any(n is not None for n in numbers) else 0) + 1
    slots: List[List] = []
    for folder in discs:
        used = sum(1 for p in folder.iterdir() if is_audio(p))
        free = max(0, max_per_folder - used)
        if free:
            slots.append([folder, free])
    if not slots and len(discs) >= max_folders:
        return []

    plan: List[FillItem] = []
    slot_index = 0
    for key, src in candidates:
        while slot_index < len(slots) and slots[slot_index][1] <= 0:
            slot_index += 1
        if slot_index >= len(slots):
            if len(slots) >= max_folders:
                break
            slots.append([usb / f"Disc {next_number:02d}", max_per_folder])
            next_number += 1
        folder, free = slots[slot_index]
        name = _car_file_name(src, Path(output_root), used_names)
        plan.append(FillItem(key=key, src=src, dest=folder / name, name=name))
        slots[slot_index][1] = free - 1
    return plan


def iter_fill(
    output_root: str | Path,
    usb_root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    max_folders: int = MAX_FOLDERS,
    order: str = "newest",
    exclude_keys: Optional[Set[str]] = None,
    dedupe_existing: bool = True,
) -> Iterator[dict]:
    """Copy the planned top-up songs one at a time, never past ``max_files``.

    *exclude_keys* are songs delivered to other drives; they are skipped and
    counted in ``skipped_elsewhere`` so the UI can say why a song was not added.
    *dedupe_existing* first removes extra copies of a song already on the drive,
    so topping it up can never leave the old duplicates behind.
    """
    _cleanup_parts(usb_root)
    restored = recover_staged(usb_root)
    deduped = _dedupe_drive(usb_root) if dedupe_existing else 0
    usb = Path(usb_root)
    space = write_capacity(usb, max_files, max_per_folder, max_folders)
    existing = space["songs"]
    song_capacity = space["song_capacity"]
    skip_elsewhere = set(exclude_keys or ())
    plan = plan_fill(
        output_root,
        usb_root,
        max_files=max_files,
        max_per_folder=max_per_folder,
        max_folders=max_folders,
        order=order,
        exclude_keys=skip_elsewhere,
    )
    yield {
        "type": "start",
        "layout": "fill",
        "usb_root": str(usb),
        "existing": existing,
        "planned": len(plan),
        "max_files": max_files,
        "song_capacity": song_capacity,
        "remaining": space["remaining"],
        "recovered": restored,
        "deduped": deduped,
        "skipped_elsewhere": len(skip_elsewhere),
    }

    on_drive = existing
    copied = skipped = 0
    capped = False
    errors: List[str] = []
    for index, item in enumerate(plan, start=1):
        if on_drive >= song_capacity:
            capped = True
            break
        if item.dest.exists() and item.dest.stat().st_size == item.src.stat().st_size:
            skipped += 1
            yield {
                "type": "file",
                "index": index,
                "total": len(plan),
                "name": item.name,
                "folder": item.dest.parent.name,
                "status": "skipped",
                "copied": copied,
                "skipped": skipped,
                "on_drive": on_drive,
            }
            continue
        try:
            _copy_file(item.src, item.dest)
            copied += 1
            on_drive += 1
            yield {
                "type": "file",
                "index": index,
                "total": len(plan),
                "name": item.name,
                "folder": item.dest.parent.name,
                "status": "copied",
                "copied": copied,
                "skipped": skipped,
                "on_drive": on_drive,
            }
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the top-up
            errors.append(f"{item.name}: {exc}")
            yield {
                "type": "file",
                "index": index,
                "total": len(plan),
                "name": item.name,
                "folder": item.dest.parent.name,
                "status": "error",
                "error": str(exc),
                "copied": copied,
                "skipped": skipped,
                "on_drive": on_drive,
            }

    yield {
        "type": "done",
        "layout": "fill",
        "total": len(plan),
        "copied": copied,
        "skipped": skipped,
        "errors": errors,
        "on_drive": on_drive,
        "song_capacity": song_capacity,
        "remaining": max(0, song_capacity - on_drive),
        "capped": capped,
        "full": on_drive >= song_capacity,
    }


class DiscWriter:
    """Append finished tracks to the drive's Disc folders, one song at a time.

    Used by a conversion job's live USB copy: it knows what the stick already
    holds, honours the per-drive song cap (which reserves room for any non-audio
    files such as car wallpapers) and can skip songs remembered from other
    drives.  Unlike the old mirror copy it never creates an Artist/Album tree,
    so the car's folder budget stays intact.
    """

    def __init__(
        self,
        usb_root: str | Path,
        output_root: str | Path,
        max_files: int = MAX_FILES,
        max_per_folder: int = MAX_PER_FOLDER,
        max_folders: int = MAX_FOLDERS,
        exclude_keys: Optional[Set[str]] = None,
        dedupe_existing: bool = True,
    ) -> None:
        self.usb = Path(usb_root)
        self.output_root = Path(output_root)
        self.max_per_folder = max_per_folder
        self.max_folders = max_folders
        self.excluded = set(exclude_keys or ())
        # Self-heal the stick before appending: an old music-video rip must not
        # survive next to the official audio just because a new job started.
        self.deduped = _dedupe_drive(self.usb) if dedupe_existing else 0
        self.index = SongIndex().scan(self.usb)
        present = iter_audio(self.usb)
        space = write_capacity(self.usb, max_files, max_per_folder, max_folders)
        self.songs = space["songs"]
        self.capacity = space["song_capacity"]
        self.entries = space["entries"]
        self.max_files = max_files
        self.used_names = {p.name.casefold() for p in present}
        self._slots: List[List] = []
        self._slot = 0
        discs = _disc_folders(self.usb)
        numbers = [_disc_number(d.name) for d in discs]
        known = [n for n in numbers if n is not None]
        self._next_number = (max(known) if known else 0) + 1
        for folder in discs:
            used = sum(1 for p in folder.iterdir() if is_audio(p))
            free = max(0, self.max_per_folder - used)
            if free:
                self._slots.append([folder, free])

    @property
    def remaining(self) -> int:
        return max(0, self.capacity - self.songs)

    @property
    def full(self) -> bool:
        return self.songs >= self.capacity

    def _folder_with_room(self) -> Tuple[Optional[Path], bool]:
        while self._slot < len(self._slots) and self._slots[self._slot][1] <= 0:
            self._slot += 1
        if self._slot < len(self._slots):
            return self._slots[self._slot][0], False
        if len(self._slots) >= self.max_folders:
            return None, False
        if self.entries + 2 > self.max_files:
            return None, False
        folder = self.usb / f"Disc {self._next_number:02d}"
        self._next_number += 1
        self._slots.append([folder, self.max_per_folder])
        self._slot = len(self._slots) - 1
        return folder, True

    def add(self, src: str | Path) -> Tuple[str, Optional[Path]]:
        """Copy one track; returns (status, destination-or-existing-path)."""
        src = Path(src)
        try:
            key, duration = file_identity(src)
        except OSError as exc:
            return "error", None
        existing = self.index.find(key, duration)
        if existing is not None:
            return "duplicate", existing.path
        if key in self.excluded:
            return "excluded", None
        if self.full:
            return "full", None
        folder, is_new = self._folder_with_room()
        if folder is None:
            return "full", None
        name = _car_file_name(src, self.output_root, self.used_names)
        dest = folder / name
        try:
            _copy_file(src, dest)
        except OSError:
            return "error", None
        self._slots[self._slot][1] -= 1
        self.songs += 1
        self.entries += 2 if is_new else 1
        self.index.add(dest, key=key, duration=duration)
        return "copied", dest


def _prune_car_dirs(usb_root: str | Path, keep: set) -> List[str]:
    """Remove audio files inside ``Disc NN`` folders that are not in the plan."""
    removed: List[str] = []
    root = Path(usb_root)
    for folder in sorted(root.glob("Disc *")):
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if path.is_file() and is_audio(path) and path not in keep:
                try:
                    path.unlink()
                    removed.append(str(path))
                except OSError:
                    continue
    return removed


def iter_car_repack(
    output_root: str | Path,
    usb_root: str | Path,
    max_files: int = MAX_FILES,
    max_per_folder: int = MAX_PER_FOLDER,
    *,
    dedupe: bool = True,
    prune: bool = False,
    exclude_keys: Optional[Iterable[str]] = None,
    dedupe_existing: bool = True,
) -> Iterator[dict]:
    """Car-safe layout: flat `Artist - file.ext` inside `Disc NN` folders.

    The head unit flattens nested folders, so a mirrored artist/album tree can
    exceed its depth/limit.  MusicSaver's own layout budget is stricter than the
    manual: 255 folders, 700 total entries and 99 songs per folder (the 2010 TSX
    nav manual lists 700 folders / 15,000 files; see README).

    *dedupe* keeps one file per song; *prune* deletes copies on the drive that
    are not part of the plan (leftovers from earlier runs).  *exclude_keys* are
    songs already delivered to another non-cleared drive: they are skipped and
    never copied, and they do not count against ``max_files``.
    """
    _cleanup_parts(usb_root)
    deduped = _dedupe_drive(usb_root) if dedupe_existing else 0
    root = Path(output_root)
    candidates, _, duplicated, excluded = _car_candidates(
        root, dedupe, exclude_keys
    )
    plan = _car_plan_from_files(root, usb_root, candidates, max_files, max_per_folder)
    total = len(plan)
    truncated = max(0, len(candidates) - total)
    copied = skipped = 0
    errors: List[str] = []
    for index, (src, dest) in enumerate(plan, start=1):
        name = dest.name
        try:
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                skipped += 1
                yield {
                    "type": "file",
                    "index": index,
                    "total": total,
                    "name": name,
                    "folder": dest.parent.name,
                    "status": "skipped",
                    "copied": copied,
                    "skipped": skipped,
                }
                continue
            _copy_file(src, dest)
            copied += 1
            yield {
                "type": "file",
                "index": index,
                "total": total,
                "name": name,
                "folder": dest.parent.name,
                "status": "copied",
                "copied": copied,
                "skipped": skipped,
            }
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the sweep
            errors.append(f"{name}: {exc}")
            yield {
                "type": "file",
                "index": index,
                "total": total,
                "name": name,
                "folder": dest.parent.name,
                "status": "error",
                "error": str(exc),
                "copied": copied,
                "skipped": skipped,
            }
    removed = _prune_car_dirs(usb_root, {dest for _, dest in plan}) if prune else []
    yield {
        "type": "done",
        "layout": "car",
        "total": total,
        "copied": copied,
        "skipped": skipped,
        "errors": errors,
        "truncated": truncated,
        "duplicates": duplicated,
        "deduped": deduped,
        "excluded": excluded,
        "skipped_elsewhere": len(set(exclude_keys or ())),
        "pruned": len(removed),
        "folders": (total + max_per_folder - 1) // max_per_folder if total else 0,
    }

