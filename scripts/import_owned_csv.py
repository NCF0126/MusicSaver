#!/usr/bin/env python3
"""Import an owned-library CSV into the persistent ownership manifest.

Usage::

    python scripts/import_owned_csv.py <csv> --source <label> [--dry-run]

The file may be a normal export with ``artist``/``title``/``album`` columns (the
aliases ``engine.importer`` accepts, including ``name``), or a one-column export
whose ``label`` holds ``Artist - Title``.  Rows with no artist or no title are
reported as skipped.  The import is idempotent: a second run over the same file
reports every row as a duplicate and adds nothing.  ``--dry-run`` reports the
same summary without writing the manifest.
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from pathlib import Path
from typing import List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine import owned  # noqa: E402
from engine.text import normalize  # noqa: E402

# Header spellings accepted by engine.importer (normalized before comparison).
_TITLE_HEADERS = (
    "name",
    "title",
    "track",
    "song",
    "track name",
    "song title",
    "tracktitle",
    "tunename",
    "songname",
)
_ARTIST_HEADERS = (
    "artist",
    "artists",
    "artist name",
    "artists name",
    "performer",
    "band",
    "albumartist",
    "album artist",
)
_ALBUM_HEADERS = ("album", "album name", "collection", "albumtitle")
_LABEL_HEADERS = ("label",)


def _read_text(path: Path) -> str:
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _sniff_delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _find_header(headers: List[str], aliases: tuple) -> Optional[str]:
    by_norm = {normalize(header): header for header in headers if header}
    for alias in aliases:
        found = by_norm.get(normalize(alias))
        if found is not None:
            return found
    return None


def _split_label(value: str) -> tuple:
    """``Artist - Title`` -> (artist, title); otherwise ("", whole label)."""
    label = (value or "").strip()
    if " - " in label:
        artist, title = label.split(" - ", 1)
        return artist.strip(), title.strip()
    return "", label


def read_rows(path: str | Path) -> List[dict]:
    """Parse *path* into the ``{artist, title, album}`` rows ``merge()`` wants."""
    text = _read_text(Path(path))
    if not text.strip():
        return []

    reader = csv.DictReader(
        io.StringIO(text), delimiter=_sniff_delimiter(text[:4096])
    )
    headers = [header for header in (reader.fieldnames or []) if header]
    artist_header = _find_header(headers, _ARTIST_HEADERS)
    title_header = _find_header(headers, _TITLE_HEADERS)
    album_header = _find_header(headers, _ALBUM_HEADERS)
    label_header = _find_header(headers, _LABEL_HEADERS)

    rows: List[dict] = []
    for raw in reader:
        artist = (raw.get(artist_header) or "").strip() if artist_header else ""
        title = (raw.get(title_header) or "").strip() if title_header else ""
        album = (raw.get(album_header) or "").strip() if album_header else ""
        if (not artist or not title) and label_header:
            label_artist, label_title = _split_label(raw.get(label_header) or "")
            artist = artist or label_artist
            title = title or label_title
        rows.append({"artist": artist, "title": title, "album": album})
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import an owned-library CSV into .state/owned.json."
    )
    parser.add_argument("csv", help="CSV export of the owned library")
    parser.add_argument(
        "--source", required=True, help="label recorded on every imported track"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report the result without writing"
    )
    args = parser.parse_args(argv)

    path = Path(args.csv).expanduser()
    if not path.is_file():
        parser.error(f"no such file: {path}")

    result = owned.merge(read_rows(path), args.source, dry_run=args.dry_run)
    print(
        "added={added} duplicate={duplicate} skipped={skipped} total={total}".format(
            **result
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
