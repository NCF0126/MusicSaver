"""Local library index: scan a music folder, search it, and resolve previews.

The Search tab can also browse music that is already on disk.  A scan walks the
tree with :func:`engine.dedupe.iter_audio` (so hidden staging directories are
skipped), opens each file exactly once with mutagen's easy interface for tags
plus stream length/bitrate, and falls back to the ``Artist - Title`` filename
and finally the parent folder when a file carries no tags.

The row list is cached in memory for a minute because the web UI searches on
every keystroke, and scanning a big library reads every file header.

Security note: :func:`resolve_audio` is the path guard for the preview
endpoint.  The browser supplies a library root and a relative path, so both
must be proven to stay inside the library before a file is streamed: no
absolute paths, no ``..`` traversal, no null bytes, no non-audio suffixes, and
no symlink may resolve outside the root.
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
from itertools import islice
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mutagen import File as MutagenFile

from .dedupe import AUDIO_EXTS, iter_audio
from .text import normalize

# A single scan must not stall the UI forever; a pathological tree can hold
# more files than anyone wants to browse in one response.
SCAN_LIMIT = 20_000

# The index is reused for one minute: long enough to make typing cheap, short
# enough that a file added or removed by a conversion job shows up promptly.
CACHE_TTL = 60.0
CACHE_MAX = 8

DEFAULT_LIMIT = 50
MAX_LIMIT = 100

# Filenames are commonly "Artist - Title"; only split on a hyphen that is
# surrounded by spaces (en/em dashes too), so "Jay-Z - 99 Problems" keeps its
# artist intact.
_STEM_SPLIT = re.compile(r"\s+[-\u2013\u2014]\s+")


class _CacheEntry:
    __slots__ = ("expires", "rows", "haystacks")

    def __init__(self, expires: float, rows: List[dict], haystacks: List[str]) -> None:
        self.expires = expires
        self.rows = rows
        self.haystacks = haystacks


_CACHE: Dict[str, _CacheEntry] = {}
_CACHE_LOCK = threading.RLock()


def _root_dir(root) -> Optional[Path]:
    """The resolved library root, or ``None`` for a blank/missing root."""
    if root is None:
        return None
    text = str(root).strip()
    if not text:
        return None
    try:
        return Path(text).expanduser().resolve()
    except (OSError, ValueError):
        return None


def _tag_text(audio, key: str) -> str:
    """First non-empty value of an easy-interface tag, stripped."""
    if audio is None:
        return ""
    try:
        values = audio.get(key)
    except Exception:  # noqa: BLE001 - a broken tag container is not fatal
        return ""
    if not values:
        return ""
    if isinstance(values, (list, tuple)):
        values = values[0] if values else ""
    return str(values).strip()


def _duration(info) -> Optional[float]:
    if info is None:
        return None
    try:
        return float(info.length)
    except (AttributeError, TypeError, ValueError):
        return None


def _bitrate(info) -> Optional[int]:
    """Bits per second from the stream header, or ``None`` when unavailable."""
    if info is None:
        return None
    try:
        return int(info.bitrate)
    except (AttributeError, TypeError, ValueError):
        pass
    # WAVEs in older mutagen builds expose only the PCM parameters.
    try:
        return int(info.bits_per_sample) * int(info.sample_rate) * int(info.channels)
    except (AttributeError, TypeError, ValueError):
        return None


def _split_stem(stem: str) -> Tuple[str, str]:
    """``(title, artist)`` from an ``Artist - Title`` stem, artist may be blank."""
    text = stem.strip()
    parts = _STEM_SPLIT.split(text, maxsplit=1)
    if len(parts) == 2:
        artist, title = parts[0].strip(), parts[1].strip()
        if title:
            return title, artist
    return text, ""


def _row_for(path: Path, root: Path) -> Optional[dict]:
    """One index row for *path*; ``None`` when the file vanished or is unreadable."""
    try:
        size = path.stat().st_size
        rel = path.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None

    try:
        audio = MutagenFile(str(path), easy=True)
    except Exception:  # noqa: BLE001 - an unreadable header uses the fallback
        audio = None
    info = getattr(audio, "info", None) if audio is not None else None

    stem_title, stem_artist = _split_stem(path.stem)
    title = _tag_text(audio, "title") or stem_title
    artist = _tag_text(audio, "artist") or stem_artist or path.parent.name
    album = _tag_text(audio, "album")

    return {
        "rel": rel,
        "title": title,
        "artist": artist,
        "album": album,
        "duration_s": _duration(info),
        "size_bytes": int(size),
        "ext": path.suffix.lower(),
        "bitrate": _bitrate(info),
    }


def _haystack(row: dict) -> str:
    """Normalised searchable text for a row (artist, title, album and path)."""
    return " ".join(
        part
        for part in (
            normalize(row.get("artist") or ""),
            normalize(row.get("title") or ""),
            normalize(row.get("album") or ""),
            normalize(row.get("rel") or ""),
        )
        if part
    )


def _prune(now: float) -> None:
    """Drop expired and excess entries (caller holds the lock)."""
    for key in [key for key, entry in _CACHE.items() if entry.expires <= now]:
        _CACHE.pop(key, None)
    while len(_CACHE) > CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))


def _index_for(root: Path) -> Tuple[List[dict], List[str], bool]:
    """Rows, their haystacks, and whether they came from the cache."""
    key = str(root)
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is not None:
            if entry.expires > now:
                return entry.rows, entry.haystacks, True
            _CACHE.pop(key, None)

    rows: List[dict] = []
    haystacks: List[str] = []
    for path in islice(iter_audio(root), SCAN_LIMIT):
        row = _row_for(path, root)
        if row is None:
            continue
        rows.append(row)
        haystacks.append(_haystack(row))

    # Start the TTL when the scan finishes: a large library can take a while,
    # and an entry that expires before it is written would never be reused.
    filled = time.monotonic()
    with _CACHE_LOCK:
        _CACHE[key] = _CacheEntry(filled + CACHE_TTL, rows, haystacks)
        _prune(filled)
    return rows, haystacks, False


def scan(root) -> List[dict]:
    """Index every audio file under *root* (newest cached index if fresh)."""
    resolved = _root_dir(root)
    if resolved is None or not resolved.is_dir():
        return []
    rows, _haystacks, _cached = _index_for(resolved)
    return [dict(row) for row in rows]


def clear_cache() -> None:
    """Forget every cached index."""
    with _CACHE_LOCK:
        _CACHE.clear()


def invalidate(root=None) -> None:
    """Forget the cached index for *root* (or every root when ``None``)."""
    if root is None:
        clear_cache()
        return
    resolved = _root_dir(root)
    if resolved is None:
        return
    with _CACHE_LOCK:
        _CACHE.pop(str(resolved), None)


def _clamp_limit(limit) -> int:
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = DEFAULT_LIMIT
    return max(1, min(wanted, MAX_LIMIT))


def _audio_url(root: Path, rel: str) -> str:
    return (
        "/api/library/preview"
        f"?root={urllib.parse.quote(str(root), safe='')}"
        f"&path={urllib.parse.quote(rel, safe='')}"
    )


def search(root, query: str = "", limit: int = DEFAULT_LIMIT) -> dict:
    """Search the local library under *root* by normalised tokens.

    Returns ``{"results": [...], "total": int, "root": str, "cached": bool}``.
    A blank query returns the first *limit* rows; otherwise every normalised
    query token must appear in the row's artist/title/album/path.  ``total``
    counts all matches, not just the returned page.  A missing root is an empty
    result rather than an error, because the UI may point at a folder that has
    not been created yet.
    """
    resolved = _root_dir(root)
    wanted = _clamp_limit(limit)
    empty = {"results": [], "total": 0, "root": str(resolved) if resolved else "", "cached": False}
    if resolved is None or not resolved.is_dir():
        return empty

    rows, haystacks, cached = _index_for(resolved)
    text = str(query or "").strip()
    tokens = normalize(text).split() if text else []

    results: List[dict] = []
    total = 0
    for row, haystack in zip(rows, haystacks):
        if tokens and not all(token in haystack for token in tokens):
            continue
        total += 1
        if len(results) >= wanted:
            continue
        selected = dict(row)
        selected["id"] = f"library:{row['rel']}"
        selected["audio_url"] = _audio_url(resolved, row["rel"])
        results.append(selected)

    return {
        "results": results,
        "total": total,
        "root": str(resolved),
        "cached": cached,
    }


def resolve_audio(root, rel) -> Path:
    """Resolve *rel* to a real audio file inside *root* or raise ``ValueError``.

    The returned path is resolved, so a caller can stream it without any
    further traversal check.  Every rejection is a ``ValueError`` with a
    message that is safe to log and show in the UI.
    """
    root_text = "" if root is None else str(root).strip()
    if not root_text:
        raise ValueError("library root is required")
    root_path = Path(root_text).expanduser()
    try:
        exists = root_path.exists()
        is_dir = root_path.is_dir()
    except (OSError, ValueError):
        exists = is_dir = False
    if not exists:
        raise ValueError(f"library root does not exist: {root_path}")
    if not is_dir:
        raise ValueError(f"library root is not a directory: {root_path}")
    base = root_path.resolve()

    rel_text = "" if rel is None else str(rel).strip()
    if not rel_text:
        raise ValueError("library path is required")
    if "\x00" in rel_text:
        raise ValueError("library path contains a null byte")
    if Path(rel_text).is_absolute():
        raise ValueError(f"library path must be relative: {rel_text}")
    if any(part == ".." for part in re.split(r"[\\/]+", rel_text)):
        raise ValueError(f"library path may not contain '..': {rel_text}")
    if Path(rel_text).suffix.lower() not in AUDIO_EXTS:
        raise ValueError(f"not an audio file: {rel_text}")

    target = (base / rel_text).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"library path escapes the library root: {rel_text}")
    if not target.exists():
        raise ValueError(f"library path does not exist: {rel_text}")
    if not target.is_file():
        raise ValueError(f"library path is not a file: {rel_text}")
    return target


__all__ = [
    "SCAN_LIMIT",
    "CACHE_TTL",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "scan",
    "search",
    "resolve_audio",
    "clear_cache",
    "invalidate",
]
