"""Persistent registry of the songs the library already owns.

Ownership is normally inferred by scanning ``output/`` (see
``app.main._owned_index``).  That breaks whenever the audio files are not on this
machine: the owner's 929-track library lives on a laptop that is offline, so
every one of those songs looks new and a re-add would duplicate it.  This module
keeps a small, durable manifest in ``.state/owned.json`` instead, independent of
the filesystem, and the API unions it with the scan when deciding what to skip.

Matching is delegated to :func:`engine.dedupe.song_key`, so a manifest row and an
audio file agree on identity (case, punctuation, source qualifiers, copy
suffixes).  Writes are atomic (temp file + :func:`os.replace`) and the JSON has
sorted keys, so the file diffs cleanly and a crash never leaves it half written.

The registry only ever *adds* tracks: an offline library that comes back does not
need to re-import its manifest, and a merge is idempotent.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from .dedupe import song_key, title_identity

STATE_VERSION = 1
STATE_FILE = "owned.json"


def state_dir() -> Path:
    """Where the manifest lives (``MUSICSAVER_STATE_DIR`` overrides it)."""
    override = os.environ.get("MUSICSAVER_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / ".state"


def registry_path() -> Path:
    """The manifest file for the current process' state directory."""
    return state_dir() / STATE_FILE


def _text(value: object) -> str:
    return str(value or "").strip()


@dataclass
class OwnedRegistry:
    """The in-memory view of ``owned.json``: song key -> track metadata."""

    tracks: Dict[str, dict] = field(default_factory=dict)
    updated_at: Optional[float] = None
    path: Path = field(default_factory=registry_path)

    @property
    def keys(self) -> Set[str]:
        """Every owned ``song_key``."""
        return set(self.tracks)

    @property
    def count(self) -> int:
        return len(self.tracks)

    @property
    def sources(self) -> List[str]:
        """Sorted labels of the imports that contributed tracks."""
        return sorted(
            {_text(entry.get("source")) for entry in self.tracks.values()} - {""}
        )

    def contains(self, artist: str, title: str) -> bool:
        """True when this artist/title is already owned."""
        if not _text(artist) or not _text(title):
            return False
        return song_key(artist, title) in self.tracks

    def merge(
        self, tracks: Iterable[dict], source: str, *, save: bool = True
    ) -> dict:
        """Add *tracks* under *source*; return added/duplicate/skipped/total.

        A row whose ``song_key(artist, title)`` is already present is a
        ``duplicate`` (never an error); a row without an artist or a title is
        ``skipped``.  The manifest is only rewritten when something was added,
        which keeps a repeated import byte-for-byte idempotent.
        """
        label = _text(source) or "unknown"
        added = duplicate = skipped = total = 0
        for row in tracks:
            total += 1
            if not isinstance(row, dict):
                skipped += 1
                continue
            artist = _text(row.get("artist"))
            title = _text(row.get("title"))
            if not artist or not title:
                skipped += 1
                continue
            key = song_key(artist, title)
            if key in self.tracks:
                duplicate += 1
                continue
            self.tracks[key] = {
                "song_key": key,
                "artist": artist,
                # Store the same cleaned title identity the key was built from.
                "title": title_identity(title),
                "album": _text(row.get("album")),
                "source": label,
            }
            added += 1

        if added and save:
            self.updated_at = time.time()
            self.save()
        return {
            "added": added,
            "duplicate": duplicate,
            "skipped": skipped,
            "total": total,
        }

    def as_dict(self) -> dict:
        return {
            "version": STATE_VERSION,
            "updated_at": self.updated_at,
            "tracks": [self.tracks[key] for key in sorted(self.tracks)],
        }

    def save(self) -> Path:
        """Write the manifest atomically (UTF-8, sorted keys, fsynced temp file)."""
        target = Path(self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        payload = json.dumps(
            self.as_dict(), ensure_ascii=False, indent=2, sort_keys=True
        ) + "\n"
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        return target


def load(path: Optional[Path] = None) -> OwnedRegistry:
    """Read the manifest; a missing, unreadable or corrupt file means "empty".

    Loading must never raise: an unusable manifest means "nothing is known to be
    owned", which is exactly what an empty registry says.
    """
    target = Path(path) if path is not None else registry_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return OwnedRegistry(path=target)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return OwnedRegistry(path=target)
    if not isinstance(data, dict):
        return OwnedRegistry(path=target)

    updated_at = data.get("updated_at")
    registry = OwnedRegistry(
        updated_at=float(updated_at)
        if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool)
        else None,
        path=target,
    )
    entries = data.get("tracks")
    if not isinstance(entries, list):
        return registry

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        artist = _text(entry.get("artist"))
        title = _text(entry.get("title"))
        key = _text(entry.get("song_key"))
        if not key:
            # A hand-written manifest may omit the key; derive it the same way
            # the rest of the engine does rather than trusting the filename.
            if not artist or not title:
                continue
            key = song_key(artist, title)
        registry.tracks[key] = {
            "song_key": key,
            "artist": artist,
            "title": title,
            "album": _text(entry.get("album")),
            "source": _text(entry.get("source")),
        }
    return registry


def merge(
    tracks: Iterable[dict],
    source: str,
    *,
    path: Optional[Path] = None,
    dry_run: bool = False,
) -> dict:
    """Load the manifest, merge *tracks*, and save (unless *dry_run*)."""
    return load(path).merge(tracks, source, save=not dry_run)
