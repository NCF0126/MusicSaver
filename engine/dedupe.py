"""Duplicate-song detection shared by the pipeline, the USB transfer and cleanup.

A "song" is identified by its normalized artist + cleaned title, so the same
recording copied from two albums (or re-converted by a second job run) collapses
to one key.  Source/video qualifiers ("(Official Video)", "(Lyric Video)",
"[4K]", "Provided to YouTube by ...") are stripped because they describe *how*
a recording was published, not which recording it is; musical version
qualifiers ("Remix", "Live", "Acoustic", "Extended", "Dub", "Edit") are kept
because those really are different recordings.

Duration is used as a guard: two files with the same key but very different
lengths are treated as different versions (radio edit vs. extended mix) and are
*not* merged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .source import source_quality
from .tagger import read_explicit, read_tags
from .text import clean_title, normalize, strip_artist_prefix

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wma", ".flac", ".ogg", ".opus", ".wav"}

# Trailing " (2)" / " (12)" markers written by collision-avoidance.
_COPY_SUFFIX = re.compile(r"\s*\((\d{1,3})\)\s*$")

# Same song versions must be this close in length to count as duplicates.  The
# floor absorbs transcode/container rounding; the ratio absorbs a music video's
# few seconds of intro/outro on a long song, while still keeping a 1s and a 6s
# file apart (which was the measured duplicate bug).
DURATION_TOLERANCE = 3.0
DURATION_TOLERANCE_RATIO = 0.03
_STRICT_DURATION_TOLERANCE = 2.0
_STRICT_DURATION_TOLERANCE_RATIO = 0.02


def duration_tolerance(a: Optional[float], b: Optional[float], *, strict: bool = False) -> float:
    """Allowed length difference for *a* and *b* to count as the same recording."""
    longest = max(float(a or 0.0), float(b or 0.0))
    if strict:
        return max(_STRICT_DURATION_TOLERANCE, _STRICT_DURATION_TOLERANCE_RATIO * longest)
    return max(DURATION_TOLERANCE, DURATION_TOLERANCE_RATIO * longest)


def same_length(a: Optional[float], b: Optional[float], *, strict: bool = False) -> bool:
    """True only when both lengths are known and close enough to be one recording.

    An unknown length can never *prove* that two files are the same recording, so
    it is never treated as a duplicate: deleting an unmeasurable file on a name
    match alone is exactly how a genuinely different version gets lost.
    """
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= duration_tolerance(a, b, strict=strict)


def strip_copy_suffix(stem: str) -> str:
    """Drop all trailing `` (2)`` copy markers from a filename stem."""
    out = (stem or "").strip()
    while True:
        stripped = _COPY_SUFFIX.sub("", out).strip()
        if stripped == out:
            return out
        out = stripped


# ---------------------------------------------------------------------------
# Source/video qualifiers: published-form noise that is not part of the song.
# ---------------------------------------------------------------------------

# Words that only describe the publishing format.  A bracketed group built
# *entirely* from these (plus filler words and a year) is dropped.
_QUALIFIER_WORDS = {
    "official", "music", "video", "videos", "audio", "lyric", "lyrics",
    "visualizer", "visualiser", "hd", "hq", "uhd", "4k", "8k", "1080p", "720p",
    "remaster", "remastered", "remasterd", "mv", "m", "v", "quality", "full",
    "the", "from", "youtube", "yt", "topic", "hdr", "explicit", "clean",
    "edited", "radio", "version", "provided", "to", "by", "stereo", "mono",
    # Record-label names that only appear inside a "Provided to YouTube by ..."
    # blurb, so the whole bracket can go.
    "sony", "universal", "warner", "entertainment", "records", "recordings",
    "label", "group", "llc", "inc", "ltd", "gmbh", "distribution", "studios",
    "vevo", "b", "s", "n",
}
# Musical version words: these change *which* recording it is, so a bracket that
# contains one of them must survive the qualifier stripping.
_MUSICAL_VERSION = re.compile(
    r"\b(?:remix|rmx|live|acoustic|unplugged|extended|edit|dub|mix|instrumental"
    r"|version|demo|reprise|remake|orchestral|piano|slowed|reverb|sped\s*up)\b",
    re.IGNORECASE,
)
_BRACKETED = re.compile(r"[\(\[]\s*([^\)\]]{1,80}?)\s*[\)\]]")
# "Provided to YouTube by Sony Music Entertainment" prepended / appended to the
# real title by YouTube metadata dumps.  The greedy label match ends at the last
# record-company word, so the song title after it survives.
_PROVIDED_PREFIX = re.compile(
    r"(?i)^\s*provided\s+to\s+youtube\s+by\s+"
    r".*\b(?:music|entertainment|records|recordings|label|group|llc|inc|ltd|gmbh"
    r"|distribution|studios|sony|universal|warner|b\.v\.|s\.a\.|n\.v\.)\b\.?\s*"
)
_PROVIDED_SUFFIX = re.compile(r"(?i)\s*\bprovided\s+to\s+youtube\s+by\b.*$")
_TRAILING_CHANNEL = re.compile(
    r"(?i)\s*[-\u2013\u2014|:/]\s*(?:youtube|yt|topic|vevo|official\s*(?:video|audio"
    r"|channel|artist))\s*$"
)
_DANGLING_SEPARATOR = re.compile(r"^[\s\-\u2013\u2014|:/]+|[\s\-\u2013\u2014|:/]+$")


def _is_source_qualifier(content: str) -> bool:
    """True when a bracketed group describes the publishing format only."""
    text = (content or "").strip()
    if not text:
        return False
    if _MUSICAL_VERSION.search(text):
        return False
    words = re.findall(r"[a-z0-9']+", text.lower())
    if not words:
        return False
    return all(word in _QUALIFIER_WORDS or word.isdigit() for word in words)


def strip_source_qualifiers(title: str) -> str:
    """Remove video/source qualifiers from *title* while keeping real versions.

    ``Song (Official Video) [4K]`` -> ``Song``; ``Song (Remix)`` -> unchanged.
    """
    if not title:
        return ""
    out = _PROVIDED_PREFIX.sub("", title)

    def _drop(match: "re.Match[str]") -> str:
        return "" if _is_source_qualifier(match.group(1)) else match.group(0)

    out = _BRACKETED.sub(_drop, out)
    out = _PROVIDED_SUFFIX.sub("", out)
    out = _TRAILING_CHANNEL.sub("", out)
    out = re.sub(r"[\(\[]\s*[\)\]]", " ", out)  # brackets emptied above
    out = re.sub(r"\s+", " ", out)
    return _DANGLING_SEPARATOR.sub("", out).strip()


def title_identity(title: str) -> str:
    """The part of a title that identifies *which recording* it is."""
    return strip_copy_suffix(strip_source_qualifiers(clean_title(title or "")))


def song_key(artist: str, title: str) -> str:
    """Stable identity for a recording: normalized artist + cleaned title.

    A leading ``Artist - `` in the title is dropped first: downloads and older
    library files sometimes store the whole ``Artist - Song`` string in the title
    tag, and that used to give the same recording two identities (which is how
    the library grew ``Song (2)`` copies).

    Source/video qualifiers and ``(2)`` copy markers are stripped so the same
    recording downloaded from different sources collapses to one key, while
    musical version qualifiers survive and keep genuinely different versions
    apart.
    """
    cleaned = title_identity(strip_artist_prefix(artist, title))
    if not cleaned:
        cleaned = title_identity(title)
    return f"{normalize(artist)}|{normalize(cleaned)}"


def iter_audio(root: str | Path, exts: Optional[Iterable[str]] = None) -> List[Path]:
    """Audio files under *root*, skipping hidden directories (staging/temp)."""
    root = Path(root)
    allowed = {e.lower() for e in exts} if exts else AUDIO_EXTS
    if not root.is_dir():
        return []
    found: List[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in allowed:
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        found.append(path)
    return found


def read_duration(path: str | Path) -> Optional[float]:
    """Track length in seconds, or None when the header cannot be read."""
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path))
        if audio is None or audio.info is None:
            return None
        return float(audio.info.length)
    except Exception:  # noqa: BLE001 - a bad header must not abort a sweep
        return None


_DISC_FOLDER = re.compile(r"^(?:disc|cd)\s*\d+$", re.IGNORECASE)


def _path_identity(path: Path) -> Tuple[str, str]:
    """(artist, title) guessed from the path when tags are absent.

    ``Artist - Title.ext`` is parsed directly; otherwise the parent folder is the
    artist (how most libraries store untagged downloads), unless that folder is a
    ``Disc NN`` car folder, which says nothing about the artist.
    """
    stem = strip_copy_suffix(path.stem)
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        return artist.strip(), title.strip()
    parent = path.parent.name
    if parent and not _DISC_FOLDER.match(parent):
        return parent.strip(), stem
    return "", stem


def file_identity(path: str | Path) -> Tuple[str, Optional[float]]:
    """Return ``(song_key, duration)`` for an audio file on disk."""
    path = Path(path)
    tags = read_tags(path)
    artist = tags.get("artist") or ""
    title = tags.get("title") or ""
    if not artist and not title:
        artist, title = _path_identity(path)
    elif not title:
        _, title = _path_identity(path)
    title = strip_artist_prefix(artist, title)
    return song_key(artist, title), read_duration(path)


def file_details(path: str | Path) -> Tuple[str, Optional[float], Optional[bool], float]:
    """Return ``(song_key, duration, explicit, source_quality)`` for a file."""
    path = Path(path)
    tags = read_tags(path)
    artist = tags.get("artist") or ""
    title = tags.get("title") or ""
    if not artist and not title:
        artist, title = _path_identity(path)
    elif not title:
        _, title = _path_identity(path)
    title = strip_artist_prefix(artist, title)
    quality = source_quality(
        [path.stem, tags.get("title", ""), tags.get("album", "")],
        uploader=artist,
    )
    return song_key(artist, title), read_duration(path), read_explicit(path), quality


@dataclass
class SongFile:
    """One physical file that satisfies a song key."""

    path: Path
    key: str
    duration: Optional[float] = None
    size: int = 0
    explicit: Optional[bool] = None
    quality: float = 0.0

    @property
    def has_copy_suffix(self) -> bool:
        return bool(_COPY_SUFFIX.search(self.path.stem))

    def sort_key(self) -> tuple:
        """Prefer official audio, explicit, the canonical name, then fuller file."""
        return (
            self.quality < 0,     # a music-video rip loses to the official audio
            not self.explicit,    # an explicit copy beats an unrated/clean one
            self.has_copy_suffix,
            -self.size,
            str(self.path),
        )


class SongIndex:
    """Map of song key -> the first/only file that holds it."""

    def __init__(self) -> None:
        self._files: Dict[str, List[SongFile]] = {}

    def __len__(self) -> int:
        return len(self._files)

    def __contains__(self, key: str) -> bool:
        return key in self._files

    def add(self, path: str | Path, *, key: Optional[str] = None,
            duration: Optional[float] = None) -> SongFile:
        path = Path(path)
        if key is None:
            key, detected = file_identity(path)
            if duration is None:
                duration = detected
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        entry = SongFile(path=path, key=key, duration=duration, size=size)
        self._files.setdefault(key, []).append(entry)
        return entry

    def scan(self, root: str | Path) -> "SongIndex":
        """Index every audio file under *root* (tags first, filename fallback)."""
        for path in iter_audio(root):
            self.add(path)
        return self

    def find(self, key: str, duration: Optional[float] = None) -> Optional[SongFile]:
        """Return an existing file for *key*, honouring the duration tolerance."""
        entries = self._files.get(key)
        if not entries:
            return None
        if duration is None:
            return entries[0]
        for entry in entries:
            if entry.duration is None:
                # Unmeasurable existing copy: reuse it rather than adding another.
                return entry
            if same_length(entry.duration, duration):
                return entry
        return None

    def paths(self) -> List[Path]:
        return [e.path for entries in self._files.values() for e in entries]


def _cluster_by_duration(
    entries: List[SongFile], *, strict: bool = False
) -> List[List[SongFile]]:
    """Split one key's files into same-length clusters (keeps versions apart).

    A file whose length cannot be read forms its own cluster: an unmeasurable
    file can never be *proven* to be the same recording as another one, and the
    duplicate reports delete the extras — so it must not be deleted on a name
    match alone.  The same applies when *every* copy is unmeasurable.
    """
    known = [e for e in entries if e.duration is not None]
    unknown = [e for e in entries if e.duration is None]
    if not known:
        return [[entry] for entry in entries]
    known.sort(key=lambda e: e.duration or 0.0)
    clusters: List[List[SongFile]] = [[known[0]]]
    for entry in known[1:]:
        anchor = clusters[-1][0]
        if same_length(anchor.duration, entry.duration, strict=strict):
            clusters[-1].append(entry)
        else:
            clusters.append([entry])
    clusters.extend([entry] for entry in unknown)
    return clusters



@dataclass
class DuplicateGroup:
    """One song with several physical copies."""

    key: str
    keeper: Path
    extras: List[Path] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "keep": str(self.keeper),
            "remove": [str(p) for p in self.extras],
        }


def duplicate_groups(
    root: str | Path,
    *,
    exts: Optional[Iterable[str]] = None,
    strict_versions: bool = False,
) -> List[DuplicateGroup]:
    """Find every song that exists more than once under *root*.

    One artist+title is one song, and files are only grouped when their lengths
    are within :func:`duration_tolerance` of each other: a 1s file and a 6s file
    with identical tags are *not* duplicates.  This is what keeps a music-video
    rip (extra intro/sound effects) and the official album audio from deleting
    each other, while still collapsing the same recording re-downloaded under a
    different source title.  Different versions normally have different titles
    too ("(Radio Edit)", "(Extended Mix)"), so they keep separate identities.

    ``strict_versions=True`` uses a tighter length tolerance (2s / 2%) for
    callers that want only near-identical copies merged.
    """
    root = Path(root)
    allowed = {e.lower() for e in exts} if exts else AUDIO_EXTS
    by_key: Dict[str, List[SongFile]] = {}
    for path in iter_audio(root, allowed):
        key, duration, explicit, quality = file_details(path)
        by_key.setdefault(key, []).append(
            SongFile(
                path=path,
                key=key,
                duration=duration,
                size=path.stat().st_size,
                explicit=explicit,
                quality=quality,
            )
        )

    groups: List[DuplicateGroup] = []
    for entries in by_key.values():
        for cluster in _cluster_by_duration(entries, strict=strict_versions):
            if len(cluster) < 2:
                continue
            cluster.sort(key=SongFile.sort_key)
            groups.append(
                DuplicateGroup(cluster[0].path, cluster[0].path, [e.path for e in cluster[1:]])
            )
    return groups


def canonical_files(
    root: str | Path,
    *,
    exts: Optional[Iterable[str]] = None,
    strict_versions: bool = False,
) -> List[Path]:
    """Every song under *root* exactly once, keeping the canonical copy."""
    root = Path(root)
    allowed = {e.lower() for e in exts} if exts else AUDIO_EXTS
    by_key: Dict[str, List[SongFile]] = {}
    for path in iter_audio(root, allowed):
        key, duration, explicit, quality = file_details(path)
        by_key.setdefault(key, []).append(
            SongFile(
                path=path,
                key=key,
                duration=duration,
                size=path.stat().st_size,
                explicit=explicit,
                quality=quality,
            )
        )
    kept: List[Path] = []
    for entries in by_key.values():
        for cluster in _cluster_by_duration(entries, strict=strict_versions):
            cluster.sort(key=SongFile.sort_key)
            kept.append(cluster[0].path)
    return sorted(kept)


@dataclass
class DedupeReport:
    files: int
    groups: int
    keep: List[Path]
    remove: List[Path]

    def as_dict(self) -> dict:
        return {
            "files": self.files,
            "unique": self.files - len(self.remove),
            "duplicates": len(self.remove),
            "groups": self.groups,
            "remove": [str(p) for p in self.remove],
        }


def plan_dedupe(
    root: str | Path,
    *,
    exts: Optional[Iterable[str]] = None,
    strict_versions: bool = False,
) -> DedupeReport:
    """Work out which files to delete, without touching the disk."""
    root = Path(root)
    allowed = {e.lower() for e in exts} if exts else AUDIO_EXTS
    files = iter_audio(root, allowed)
    groups = duplicate_groups(root, exts=allowed, strict_versions=strict_versions)
    keep = [g.keeper for g in groups]
    remove = [p for g in groups for p in g.extras]
    return DedupeReport(files=len(files), groups=len(groups), keep=keep, remove=remove)


def apply_dedupe(report: DedupeReport) -> int:
    """Delete the extras in *report*; returns how many files were removed."""
    removed = 0
    for path in report.remove:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed
