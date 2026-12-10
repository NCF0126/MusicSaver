"""Persistent memory of which songs were delivered to which USB drive.

A drive is identified by its FAT volume UUID when the system exposes one, so
re-plugging the same stick is recognised across reboots and re-mounts.  The
memory survives app restarts because it is a small JSON file on disk, not
in-process state.

The record answers two questions:

* "what is on *this* drive?" — used to avoid re-adding songs (and to show the
  drive as known when it is plugged back in).
* "what did I already give to my *other* drive?" — optional; when enabled, a
  fill for drive #2 skips every song that was already delivered to drive #1,
  so a large playlist can be split across several sticks without overlap.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

STATE_VERSION = 1

# Preference key: skip songs that were already delivered to another drive.
REMEMBER_PREVIOUS = "remember_previous_drives"

# Preference key: songs per drive. 700 is MusicSaver's conservative entry budget
# for cheap flash and the head unit's indexer, not the car's published ceiling
# (the 2010 TSX nav manual lists 700 folders / 15,000 files for this CU2 unit).
# 692 leaves eight directory entries spare for the Disc folders, for anyone who
# wants to be certain the unit is not counting folders against the file limit.
SONG_CAP = "max_songs"
DEFAULT_SONG_CAP = 700


def default_state_path() -> Path:
    """`<project>/.state/drives.json`, overridable for tests/deployments."""
    override = os.environ.get("MUSICSAVER_STATE_DIR")
    base = Path(override) if override else Path(__file__).resolve().parent.parent / ".state"
    return base / "drives.json"


@dataclass
class DriveRecord:
    """What we know about one physical drive."""

    key: str
    label: str = ""
    uuid: str = ""
    serial: str = ""
    device: str = ""
    mount: str = ""
    size_bytes: int = 0
    songs: Dict[str, str] = field(default_factory=dict)  # song key -> file name
    first_seen: float = 0.0
    last_seen: float = 0.0
    last_sync: Optional[float] = None

    def touch(self) -> None:
        now = time.time()
        if not self.first_seen:
            self.first_seen = now
        self.last_seen = now

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "uuid": self.uuid,
            "serial": self.serial,
            "device": self.device,
            "mount": self.mount,
            "size_bytes": self.size_bytes,
            "songs": self.songs,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "last_sync": self.last_sync,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DriveRecord":
        return cls(
            key=str(data.get("key") or ""),
            label=str(data.get("label") or ""),
            uuid=str(data.get("uuid") or ""),
            serial=str(data.get("serial") or ""),
            device=str(data.get("device") or ""),
            mount=str(data.get("mount") or ""),
            size_bytes=int(data.get("size_bytes") or 0),
            songs=dict(data.get("songs") or {}),
            first_seen=float(data.get("first_seen") or 0.0),
            last_seen=float(data.get("last_seen") or 0.0),
            last_sync=float(data["last_sync"]) if data.get("last_sync") else None,
        )


def drive_key(drive: Optional[dict], mount: Optional[str] = None) -> str:
    """Stable identifier for a drive: UUID, else label+serial, else the mount."""
    part = {}
    if drive:
        parts = drive.get("partitions") or []
        part = parts[0] if parts else {}
    uuid = (part.get("uuid") or drive.get("uuid") or "") if drive else ""
    if uuid:
        return f"uuid:{uuid}"
    label = (part.get("label") or "") if drive else ""
    serial = (drive.get("serial") or "") if drive else ""
    if label and serial:
        return f"label:{label}|serial:{serial}"
    if label:
        size = int(drive.get("size_bytes") or 0) if drive else 0
        return f"label:{label}|size:{size}"
    if mount:
        return f"path:{os.path.realpath(mount)}"
    device = (drive.get("device") or "") if drive else ""
    return f"device:{device}" if device else "unknown"


class DriveMemory:
    """JSON-backed drive history with an on/off switch for cross-drive memory."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_state_path()
        self._lock = threading.RLock()
        self.drives: Dict[str, DriveRecord] = {}
        self.preferences: Dict[str, object] = {
            REMEMBER_PREVIOUS: True,
            SONG_CAP: DEFAULT_SONG_CAP,
        }
        self.loaded = False
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> None:
        with self._lock:
            self.loaded = True
            if not self.path.is_file():
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - a damaged file must not break the app
                self._quarantine()
                return
            if not isinstance(data, dict):
                self._quarantine()
                return
            records = data.get("drives") or {}
            if isinstance(records, dict):
                for record in records.values():
                    if isinstance(record, dict) and record.get("key"):
                        parsed = DriveRecord.from_dict(record)
                        self.drives[parsed.key] = parsed
            prefs = data.get("preferences") or {}
            if isinstance(prefs, dict):
                for name, value in prefs.items():
                    if isinstance(value, (bool, int)):
                        self.preferences[str(name)] = value
            self.preferences.setdefault(REMEMBER_PREVIOUS, True)
            self.preferences.setdefault(SONG_CAP, DEFAULT_SONG_CAP)

    def save(self) -> None:
        """Write atomically: a crash mid-write must not lose the history."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": STATE_VERSION,
                "updated_at": time.time(),
                "preferences": self.preferences,
                "drives": {key: rec.as_dict() for key, rec in self.drives.items()},
            }
            tmp = self.path.with_name(self.path.name + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)

    def _quarantine(self) -> None:
        """Keep a damaged file around instead of silently overwriting it."""
        try:
            backup = self.path.with_name(f"{self.path.name}.bad-{int(time.time())}")
            os.replace(self.path, backup)
        except OSError:
            pass

    # ----------------------------------------------------------- preferences
    @property
    def remember_previous(self) -> bool:
        return bool(self.preferences.get(REMEMBER_PREVIOUS, True))

    @property
    def max_songs(self) -> int:
        """Songs per drive: 700 by default, or a lower safe cap."""
        try:
            value = int(self.preferences.get(SONG_CAP, DEFAULT_SONG_CAP))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value = DEFAULT_SONG_CAP
        return max(1, min(DEFAULT_SONG_CAP, value))

    def set_max_songs(self, value: int) -> int:
        with self._lock:
            try:
                wanted = int(value)
            except (TypeError, ValueError):
                wanted = DEFAULT_SONG_CAP
            self.preferences[SONG_CAP] = max(1, min(DEFAULT_SONG_CAP, wanted))
            self.save()
        return self.max_songs

    def set_remember_previous(self, value: bool) -> bool:
        with self._lock:
            self.preferences[REMEMBER_PREVIOUS] = bool(value)
            self.save()
        return self.remember_previous

    # --------------------------------------------------------------- records
    def upsert(self, key: str, **fields) -> DriveRecord:
        with self._lock:
            record = self.drives.get(key) or DriveRecord(key=key)
            for name in ("label", "uuid", "serial", "device", "mount", "size_bytes"):
                if fields.get(name) is not None:
                    setattr(record, name, fields[name])
            record.touch()
            self.drives[key] = record
            return record

    def record_drive(self, drive: Optional[dict], mount: Optional[str] = None) -> DriveRecord:
        """Remember a mounted drive's identity (and update its last-seen time)."""
        key = drive_key(drive, mount)
        part = {}
        if drive and drive.get("partitions"):
            part = drive["partitions"][0]
        return self.upsert(
            key,
            label=part.get("label") or "",
            uuid=part.get("uuid") or "",
            serial=(drive or {}).get("serial") or "",
            device=(drive or {}).get("device") or "",
            mount=mount or "",
            size_bytes=int((drive or {}).get("size_bytes") or 0),
        )

    def merge_songs(self, key: str, songs: Dict[str, str]) -> DriveRecord:
        """Add songs to a drive's history (never drops an existing entry)."""
        with self._lock:
            record = self.drives.get(key) or DriveRecord(key=key)
            for song_key, name in songs.items():
                record.songs[song_key] = name
            record.last_sync = time.time()
            record.touch()
            self.drives[key] = record
            self.save()
            return record

    def replace_songs(self, key: str, songs: Dict[str, str]) -> DriveRecord:
        """Set a drive's history to exactly *songs*."""
        with self._lock:
            record = self.drives.get(key) or DriveRecord(key=key)
            record.songs = dict(songs)
            record.last_sync = time.time()
            record.touch()
            self.drives[key] = record
            self.save()
            return record

    def forget(self, key: str) -> bool:
        with self._lock:
            existed = self.drives.pop(key, None) is not None
            if existed:
                self.save()
            return existed

    def clear_drive(self, key: str) -> bool:
        """Release a drive's songs so they stop blocking other drives.

        This is the "cleared" release the UI exposes: after it, the songs that
        were delivered to *key* are no longer treated as belonging to another
        drive, so they may be copied to a different stick again.  It is an alias
        for :meth:`forget` (the history itself is what is being released).
        """
        return self.forget(key)

    def get(self, key: str) -> Optional[DriveRecord]:
        return self.drives.get(key)

    def keys_on_other_drives(self, current_key: Optional[str]) -> set:
        """Every song key delivered to any drive other than *current_key*."""
        with self._lock:
            keys: set = set()
            for key, record in self.drives.items():
                if current_key and key == current_key:
                    continue
                keys.update(record.songs.keys())
            return keys

    def songs_on_other_drives(self, current_key: Optional[str]) -> Dict[str, str]:
        """Map every song key held by another drive to that drive's label.

        Used by the cross-drive dedupe report: a song on the mounted drive whose
        key appears in this mapping is a duplicate of a song on a different,
        non-cleared drive.  When several other drives hold the same song, the
        most recently seen one owns it (the mapping stays one label per song).
        A drive without a label is named by its stable key.
        """
        with self._lock:
            owners: Dict[str, str] = {}
            records = sorted(
                self.drives.values(),
                key=lambda r: (r.last_seen or 0.0, r.key),
                reverse=True,
            )
            for record in records:
                if current_key and record.key == current_key:
                    continue
                label = record.label or record.key or "(unknown drive)"
                for song in record.songs:
                    owners.setdefault(song, label)
            return owners

    def summary(self, current_key: Optional[str] = None) -> dict:
        with self._lock:
            drives = sorted(
                self.drives.values(), key=lambda r: r.last_seen or 0.0, reverse=True
            )
            return {
                "remember_previous_drives": self.remember_previous,
                REMEMBER_PREVIOUS: self.remember_previous,
                "max_songs": self.max_songs,
                "drives": [
                    {
                        "key": r.key,
                        "label": r.label or "(no label)",
                        "songs": len(r.songs),
                        "last_seen": r.last_seen,
                        "last_sync": r.last_sync,
                        "mount": r.mount,
                        "device": r.device,
                        "current": bool(current_key) and r.key == current_key,
                    }
                    for r in drives
                ],
                "total_drives": len(drives),
            }


def deliverable_keys(memory: DriveMemory, current_key: Optional[str]) -> set:
    """Song keys to skip on *current_key* because another drive already has them."""
    if not memory.remember_previous:
        return set()
    return memory.keys_on_other_drives(current_key)
