"""Playlist curation: parse a Spotify export, filter/dedupe, and work out which
tracks are still missing from the local music folder.

This consolidates the loose scripts that lived in /home/john/spotdl/ (parse,
filter_music, build_final_manifest, filter_manifest, find_missing,
sync_manifest, update_manifest, rebuild_remaining, strip_bloat) into one tested
pipeline. The CSV is the source of truth; the manifest files are just derived
views.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .importer import CSVFormatError, load_tracks
from .models import Track
from .text import explicit_from_text, normalize

AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".webm", ".ogg", ".flac", ".wav", ".aac"}

DEFAULT_KEYWORDS = [
    r"\bextended mix\b",
    r"\bclub mix\b",
    r"\bdub mix\b",
    r"\bclub edit\b",
    r"\btech house\b",
    r"\bdeep house\b",
    r"\bhouse mix\b",
    r"\bextended version\b",
    r"\bvip mix\b",
    r"\boriginal mix\b",
]


class CurationError(ValueError):
    pass


@dataclass
class CurationConfig:
    banned_artists: set = field(default_factory=set)
    keywords: List[str] = field(default_factory=lambda: list(DEFAULT_KEYWORDS))
    # Genre names (substring, case-insensitive) to drop when online metadata is
    # available, e.g. ["house"] catches "House", "Deep House", "Techno/House".
    blocked_genres: List[str] = field(default_factory=list)
    keep_artists: set = field(default_factory=set)
    drop_single_track_artists: bool = False


def load_config(path: Optional[str | Path] = None) -> CurationConfig:
    """Load `curation.yaml` if present; otherwise use code defaults."""
    config = CurationConfig()
    if path is None:
        path = Path(__file__).resolve().parent.parent / "curation.yaml"
    path = Path(path)
    if not path.is_file():
        return config
    try:
        import yaml
    except ImportError:  # pragma: no cover
        return config
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # pragma: no cover - a broken config must not break the app
        return config
    config.banned_artists = {normalize(a) for a in data.get("banned_artists") or [] if a}
    keywords = data.get("keywords")
    if keywords:
        config.keywords = [str(k) for k in keywords]
    config.blocked_genres = [
        str(g).strip() for g in (data.get("blocked_genres") or []) if str(g).strip()
    ]
    config.keep_artists = {normalize(a) for a in data.get("keep_artists") or [] if a}
    config.drop_single_track_artists = bool(data.get("drop_single_track_artists", False))
    return config


def filter_tracks(tracks: List[Track], config: CurationConfig) -> Tuple[List[Track], List[dict]]:
    """Drop banned artists and keyword-matched filler; return (kept, dropped)."""
    keyword_res = [re.compile(k, re.IGNORECASE) for k in config.keywords]
    kept: List[Track] = []
    dropped: List[dict] = []
    for track in tracks:
        if normalize(track.artist) in config.banned_artists:
            dropped.append({"label": track.label(), "reason": "banned artist"})
            continue
        haystack = f"{track.title} {track.album}"
        hit = next((r for r in keyword_res if r.search(haystack)), None)
        if hit is not None:
            dropped.append({"label": track.label(), "reason": f"keyword: {hit.pattern}"})
            continue
        kept.append(track)
    return kept, dropped


def drop_single_track_artists(
    tracks: List[Track], config: CurationConfig
) -> Tuple[List[Track], List[dict]]:
    """Drop one-track artists unless they are explicitly kept."""
    counts: Dict[str, int] = {}
    for track in tracks:
        key = normalize(track.artist)
        counts[key] = counts.get(key, 0) + 1
    kept: List[Track] = []
    dropped: List[dict] = []
    for track in tracks:
        key = normalize(track.artist)
        if counts.get(key, 0) == 1 and key not in config.keep_artists:
            dropped.append({"label": track.label(), "reason": "single-track artist"})
        else:
            kept.append(track)
    return kept, dropped


def write_manifest(tracks: List[Track], path: str | Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(track.label() for track in tracks)
    path.write_text(body + ("\n" if body else ""), encoding="utf-8")
    return str(path)


def read_manifest_text(text: str) -> List[Track]:
    """Parse `Artist - Title` lines into Tracks."""
    tracks: List[Track] = []
    for index, line in enumerate((l.strip() for l in text.splitlines()), start=1):
        if not line:
            continue
        if " - " in line:
            artist, title = line.split(" - ", 1)
        else:
            artist, title = "", line
        title = title.strip()
        tracks.append(
            Track(
                title=title,
                artist=artist.strip(),
                row_index=index,
                explicit=explicit_from_text(title),
            )
        )
    return tracks


def read_manifest(path: str | Path) -> List[Track]:
    path = Path(path)
    if not path.is_file():
        raise CurationError(f"manifest not found: {path}")
    return read_manifest_text(path.read_text(encoding="utf-8"))


def _looks_like_manifest(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return " - " in stripped
    return False


def load_rows(path: str | Path) -> List[Track]:
    """Load a playlist from a Spotify CSV *or* a plain `Artist - Title` manifest.

    The curation UI may be pointed at either file, so a manifest is detected
    before the CSV column detector ever runs (otherwise its first line is
    mistaken for a header row).
    """
    path = Path(path)
    if not path.is_file():
        raise CurationError(f"playlist not found: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise CurationError("playlist is empty")
    if _looks_like_manifest(text):
        return read_manifest_text(text)
    try:
        return load_tracks(path).tracks
    except CSVFormatError as exc:
        raise CurationError(
            f"{exc} If this file is a plain 'Artist - Title' manifest, make sure "
            "every line has an ' - ' separator."
        ) from exc


def load_playlist(source):
    """Load a CSV **or** a plain `Artist - Title` manifest into an ImportResult.

    Used by the library/job input path so a manifest can be fed straight to the
    downloader instead of only a CSV export.
    """
    from .importer import ImportResult, _read_text

    text = _read_text(source)
    if not text.strip():
        raise CurationError("playlist is empty")
    if _looks_like_manifest(text):
        return ImportResult(tracks=read_manifest_text(text), skipped=[], column_map={})
    return load_tracks(source)


def _disk_index(music_dir: str | Path) -> List[Tuple[Path, str, str]]:
    entries: List[Tuple[Path, str, str]] = []
    root = Path(music_dir)
    if not root.is_dir():
        return entries
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        parent = normalize(path.parent.name)
        title = normalize(path.stem)
        entries.append((path, f"{parent} {title}".strip(), title))
    return entries


def match_disk(
    tracks: List[Track], music_dir: str | Path, threshold: float = 0.80
) -> dict:
    """Match manifest tracks to files already on disk; return matched/remaining."""
    entries = _disk_index(music_dir)
    used: set = set()
    matched: List[Track] = []
    remaining: List[Track] = []

    # Pass 1: normalized containment (fast, handles "Artist - Title" file names).
    for track in tracks:
        want = normalize(track.label())
        hit = None
        for index, (_, full, _title) in enumerate(entries):
            if index in used:
                continue
            if want and (want in full or full in want):
                hit = index
                break
        if hit is None:
            remaining.append(track)
        else:
            used.add(hit)
            matched.append(track)

    # Pass 2: fuzzy match what is left.
    still: List[Track] = []
    for track in remaining:
        want_full = normalize(track.label())
        want_title = normalize(track.title)
        best_score = 0.0
        best_index = None
        for index, (_, full, title) in enumerate(entries):
            if index in used:
                continue
            score = max(
                SequenceMatcher(None, want_full, full).ratio(),
                SequenceMatcher(None, want_title, title).ratio(),
            )
            if score > best_score:
                best_score, best_index = score, index
        if best_index is not None and best_score >= threshold:
            used.add(best_index)
            matched.append(track)
        else:
            still.append(track)

    return {"matched": matched, "remaining": still, "disk_files": len(entries)}


def build_manifest(
    csv_path: str | Path,
    manifest_dir: str | Path,
    config: Optional[CurationConfig] = None,
    *,
    drop_singles: bool = False,
) -> dict:
    """Parse + filter (+ optional dedupe) the CSV into `manifest_final.txt`."""
    config = config or load_config()
    tracks = load_rows(csv_path)
    kept, dropped = filter_tracks(tracks, config)
    if drop_singles:
        kept, extra = drop_single_track_artists(kept, config)
        dropped.extend(extra)

    out_dir = Path(manifest_dir)
    manifest = write_manifest(kept, out_dir / "manifest_final.txt")
    dropped_file = out_dir / "dropped_tracks.txt"
    dropped_file.write_text(
        "\n".join(f"[{item['reason']}] {item['label']}" for item in dropped) + ("\n" if dropped else ""),
        encoding="utf-8",
    )
    return {
        "source_tracks": len(tracks),
        "kept": len(kept),
        "dropped": len(dropped),
        "manifest": manifest,
        "dropped_file": str(dropped_file),
    }


def compute_remaining(
    csv_path: str | Path,
    music_dir: str | Path,
    manifest_dir: str | Path,
    config: Optional[CurationConfig] = None,
    *,
    drop_singles: bool = False,
    threshold: float = 0.80,
) -> dict:
    """Build the manifest, match it against disk, and write `manifest_remaining.txt`."""
    build = build_manifest(csv_path, manifest_dir, config, drop_singles=drop_singles)
    tracks = read_manifest(build["manifest"])
    match = match_disk(tracks, music_dir, threshold)
    remaining_path = Path(manifest_dir) / "manifest_remaining.txt"
    write_manifest(match["remaining"], remaining_path)
    return {
        **build,
        "disk_files": match["disk_files"],
        "matched": len(match["matched"]),
        "remaining": len(match["remaining"]),
        "remaining_file": str(remaining_path),
    }


def strip_bloat(music_dir: str | Path, dry_run: bool = False) -> dict:
    """Re-wrap .m4a files with ffmpeg `-c:a copy` to drop metadata/cover bloat."""
    root = Path(music_dir)
    files = [
        p for p in root.rglob("*.m4a") if p.is_file() and not p.name.startswith(".temp_")
    ]
    fixed = 0
    if dry_run:
        return {"files": len(files), "stripped": 0, "dry_run": True}
    for path in files:
        tmp = path.with_name(f".temp_{path.name}")
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(path), "-vn", "-c:a", "copy",
                "-movflags", "+faststart", str(tmp), "-loglevel", "error",
            ],
            capture_output=True,
        )
        if proc.returncode == 0 and tmp.is_file():
            tmp.replace(path)
            fixed += 1
        elif tmp.exists():
            tmp.unlink()
    return {"files": len(files), "stripped": fixed, "dry_run": False}
