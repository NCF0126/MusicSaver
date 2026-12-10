"""Build the destination tree, sanitize names, avoid collisions, write reports."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from .models import Track, TrackResult
from .presets import Preset
from .text import clean_title, sanitize_filename, smart_component


def _template_values(
    track: Track,
    *,
    title: Optional[str] = None,
    album: Optional[str] = None,
    artist: Optional[str] = None,
) -> dict:
    """Templating values for the path, optionally overridden by catalogue data.

    ``None`` means "use the CSV row's value", while an empty string is a real
    value and therefore falls through to the same "Unknown Artist/Album/Title"
    fallbacks a blank CSV field hits.  The Track is only read, never modified.
    """
    artist_name = track.artist if artist is None else artist
    album_name = track.album if album is None else album
    title_name = track.title if title is None else title
    # An over-long value is capped by :func:`smart_component` when the actual
    # path component is built; capping here at 48 would cut the title before the
    # filename template ever saw it (the "Downtown (feat. Melle Mel..." bug).
    artist = sanitize_filename(artist_name, max_len=200) or "Unknown Artist"
    album = sanitize_filename(album_name, max_len=200) if album_name else "Unknown Album"
    title = sanitize_filename(clean_title(title_name) or title_name, max_len=200) or "Unknown Title"
    return {
        "artist": artist,
        "album": album,
        "title": title,
        "track_number": int(track.track_number) if track.track_number else 0,
        "disc_number": int(track.disc_number) if track.disc_number else 0,
        "year": track.year or "",
    }


def relative_path(
    track: Track,
    preset: Preset,
    *,
    title: Optional[str] = None,
    album: Optional[str] = None,
    artist: Optional[str] = None,
) -> Path:
    """Compute the <dir>/<filename> path (without collision handling).

    ``title`` / ``album`` / ``artist`` override the CSV row's values.  That is
    how catalogue metadata reaches the folder tree: the manifest has no album
    column, so using the raw Track put every rebuilt file in
    ``Artist/Unknown Album`` even though its TALB tag named the real album.
    ``None`` keeps the row's value; the input Track is never modified.
    """
    values = _template_values(track, title=title, album=album, artist=artist)
    try:
        folder = preset.folder_template.format(**values)
    except (KeyError, ValueError):
        folder = f"{values['artist']}/{values['album']}"
    try:
        stem = preset.filename_template.format(**values)
    except (KeyError, ValueError):
        stem = f"{values['track_number']:02d} - {values['title']}"
    # When the CSV has no track number, drop a leading "00 - " so songs don't all
    # sort under a meaningless zero prefix on the head unit.
    if not values["track_number"]:
        stem = re.sub(r"^0+\s*-\s*", "", stem)
    stem = smart_component(stem, max_len=60) or "Unknown"
    parts = [
        smart_component(p, max_len=48)
        for p in folder.replace("\\", "/").split("/")
        if p.strip()
    ]
    return Path(*parts, f"{stem}.{preset.extension}") if parts else Path(f"{stem}.{preset.extension}")


def unique_path(output_root: str | Path, rel: Path) -> Path:
    """Return a collision-free absolute destination path."""
    dest = Path(output_root) / rel
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    parent = dest.parent
    n = 2
    while True:
        candidate = parent / f"{stem} ({n}){suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def write_report(results: List[TrackResult], output_root: str | Path) -> Dict[str, str]:
    """Write report.json and report.csv into the output root.

    The CSV columns are taken from :meth:`TrackResult.to_dict` itself, so every
    field the job records (including ``explicit`` and the per-track ``error`` of
    an unresolved row) reaches the report — the previous fixed column list
    omitted ``explicit`` and made the whole job fail while writing its report.
    """
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    rows = [r.to_dict() for r in results]

    json_path = root / "report.json"
    json_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    fieldnames = list(TrackResult(row_index=0, label="", status="").to_dict())
    csv_path = root / "report.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    return {"json": str(json_path), "csv": str(csv_path)}
