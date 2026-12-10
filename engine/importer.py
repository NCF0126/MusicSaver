"""CSV import: delimiter sniffing, column auto-detection, row normalization."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, TextIO, Union

from .models import Track
from .text import explicit_from_text, normalize, split_features


class CSVFormatError(ValueError):
    """Raised when a CSV cannot be mapped to at least title + artist."""


@dataclass
class ImportResult:
    tracks: List[Track] = field(default_factory=list)
    skipped: List[dict] = field(default_factory=list)
    column_map: Dict[str, str] = field(default_factory=dict)

    def summary(self) -> dict:
        return {
            "tracks": len(self.tracks),
            "skipped": len(self.skipped),
            "column_map": self.column_map,
        }


# Canonical field -> accepted header spellings (compared after normalize()).
_COLUMN_ALIASES: Dict[str, List[str]] = {
    "title": ["name", "title", "track", "song", "track name", "song title", "tracktitle", "tunename", "songname"],
    "artist": ["artist", "artists", "artist name", "artists name", "performer", "band", "albumartist", "album artist"],
    "album": ["album", "album name", "collection", "albumtitle"],
    "track_number": ["track number", "track #", "tracknumber", "track no", "track no.", "number"],
    "disc_number": ["disc number", "disc #", "discnumber", "disc no", "disc"],
    "year": ["year", "date", "release date", "released", "original date"],
    "source_ref": ["id", "uri", "spotify id", "track id", "isrc", "track uri", "spotify track id"],
    "explicit": [
        "explicit",
        "is explicit",
        "explicit content",
        "explicit lyrics",
        "explicit (yes/no)",
        "content rating",
        "advisory",
    ],
}


def _normalize_header(value: str) -> str:
    return normalize(value)


def detect_columns(fieldnames: Iterable[Optional[str]]) -> Dict[str, Optional[str]]:
    """Map canonical fields to actual CSV headers using alias matching.

    Returns a dict with every canonical key present (value None when unmatched).
    Raises CSVFormatError when title or artist cannot be detected.
    """
    headers = [h for h in fieldnames if h is not None]
    by_norm = {_normalize_header(h): h for h in headers}
    mapping: Dict[str, Optional[str]] = {k: None for k in _COLUMN_ALIASES}

    for canonical, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            key = _normalize_header(alias)
            if key in by_norm:
                mapping[canonical] = by_norm[key]
                break

    if mapping["title"] is None or mapping["artist"] is None:
        raise CSVFormatError(
            "Could not detect required columns (title/artist). "
            f"Headers found: {headers}. "
            "Expected something like 'name'/'title' and 'artist'."
        )
    return mapping


def _parse_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    m = re.match(r"\s*(\d+)", str(value))
    return int(m.group(1)) if m else None


def _parse_bool(value: Optional[str]) -> Optional[bool]:
    """Parse the usual explicit/clean spellings exports use; None when unsure."""
    if value is None:
        return None
    text = normalize(str(value))
    if not text:
        return None
    if text in {"true", "yes", "y", "1", "explicit", "e", "explicit version"}:
        return True
    if text in {
        "false",
        "no",
        "n",
        "0",
        "clean",
        "clean version",
        "not explicit",
        "non explicit",
        "nonexplicit",
        "notexplicit",
        "not explicit lyrics",
    }:
        return False
    return None


def _read_text(path_or_text: Union[str, Path, TextIO, bytes, io.TextIOBase]) -> str:
    if isinstance(path_or_text, Path):
        raw = path_or_text.read_bytes()
    elif isinstance(path_or_text, str):
        # A string that contains newlines is CSV content; otherwise it may be a
        # filesystem path to an existing file.
        if "\n" in path_or_text or "\r" in path_or_text:
            return path_or_text
        candidate = Path(path_or_text)
        if candidate.is_file():
            raw = candidate.read_bytes()
        else:
            return path_or_text
    elif isinstance(path_or_text, bytes):
        raw = path_or_text
    else:  # file-like
        data = path_or_text.read()
        if isinstance(data, bytes):
            raw = data
        else:
            return data
    # Most exports (Spotify/iTunes) are UTF-8 with optional BOM; fall back to latin-1.
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _sniff_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        return ","


def load_tracks(source: Union[str, Path, TextIO, bytes]) -> ImportResult:
    """Parse a CSV (path, raw bytes, or file-like) into Track objects."""
    text = _read_text(source)
    if not text.strip():
        raise CSVFormatError("CSV is empty.")

    delimiter = _sniff_delimiter(text[:4096])
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise CSVFormatError("CSV has no header row.")

    column_map = detect_columns(reader.fieldnames)
    result = ImportResult(column_map={k: v or "" for k, v in column_map.items()})

    seen = set()
    for i, row in enumerate(reader, start=1):
        title_raw = (row.get(column_map["title"]) or "").strip()
        artist_raw = (row.get(column_map["artist"]) or "").strip()
        if not title_raw and not artist_raw:
            result.skipped.append({"row": i, "reason": "empty title and artist"})
            continue
        if not title_raw:
            result.skipped.append({"row": i, "reason": "missing title"})
            continue
        if not artist_raw:
            result.skipped.append({"row": i, "reason": "missing artist"})
            continue

        primary_artist, features = split_features(artist_raw, title_raw)
        album = (row.get(column_map["album"]) or "").strip() if column_map["album"] else ""
        track_number = _parse_int(row.get(column_map["track_number"])) if column_map["track_number"] else None
        disc_number = _parse_int(row.get(column_map["disc_number"])) if column_map["disc_number"] else None
        year = (row.get(column_map["year"]) or "").strip() if column_map["year"] else None
        source_ref = (row.get(column_map["source_ref"]) or "").strip() if column_map["source_ref"] else None

        # Explicitness: the CSV column wins; otherwise a "(Explicit)"/"(Clean)"
        # marker in the title or album is honoured before clean_title strips it.
        explicit = None
        if column_map["explicit"]:
            explicit = _parse_bool(row.get(column_map["explicit"]))
        if explicit is None:
            explicit = explicit_from_text(title_raw, album)

        key = f"{normalize(primary_artist)}|{normalize(title_raw)}"
        if key in seen:
            result.skipped.append({"row": i, "reason": "duplicate of an earlier row"})
            continue
        seen.add(key)

        result.tracks.append(
            Track(
                title=title_raw,
                artist=primary_artist or artist_raw,
                album=album,
                track_number=track_number,
                disc_number=disc_number,
                year=year or None,
                source_ref=source_ref or None,
                row_index=i,
                features=features,
                explicit=explicit,
            )
        )

    if not result.tracks:
        raise CSVFormatError("No usable rows found in the CSV.")
    return result


def import_csv(source: Union[str, Path, TextIO, bytes]) -> ImportResult:
    """Alias kept explicit for the public API."""
    return load_tracks(source)
