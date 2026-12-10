"""End-to-end per-track pipeline: resolve -> transcode -> tag -> organize."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from .dedupe import SongIndex, read_duration, song_key
from .models import Track, TrackResult
from .organizer import relative_path, unique_path
from .presets import Preset
from .resolver import Resolver
from .tagger import tag_file
from .transcoder import transcode

ProgressCb = Callable[[TrackResult], None]

# Stable, machine-readable prefix: job failures[] entries can be grouped by it.
UNRESOLVED_PREFIX = "unresolved: "
UNRESOLVED_NO_DOWNLOADS = UNRESOLVED_PREFIX + "not found — no local match (downloads disabled)"
UNRESOLVED_LOCAL_REJECTED = UNRESOLVED_PREFIX + "not found — no acceptable local match (downloads disabled)"
UNRESOLVED_DOWNLOAD_MISSED = (
    UNRESOLVED_PREFIX + "not found — no acceptable official/catalogue match; download missed"
)
# Kept for older callers/tests that only look for "not found" in the reason.
UNRESOLVED_ERROR = UNRESOLVED_NO_DOWNLOADS


def unresolved_reason(resolver: object) -> str:
    """Truthful reason a resolve returned nothing.

    The old text always said "download disabled or missed", which was false on
    every run with downloads turned on.  The resolver itself decides why it gave
    up, so this reports what can actually be observed: whether downloads were
    allowed and whether the local library offered any candidate at all.
    """
    downloads = bool(getattr(resolver, "enable_download", False))
    try:
        candidates = int(getattr(getattr(resolver, "library", None), "size", 0) or 0)
    except Exception:  # noqa: BLE001 - a missing/unreadable library is "no candidates"
        candidates = 0
    if not downloads:
        return UNRESOLVED_LOCAL_REJECTED if candidates else UNRESOLVED_NO_DOWNLOADS
    return UNRESOLVED_DOWNLOAD_MISSED


def catalogue_metadata(track: Track, resolved: object) -> Tuple[str, str, str, Optional[bool]]:
    """Return ``(title, album, artist, explicit)`` to write into the file.

    The catalogue (Deezer) metadata carried on the resolved file is the truth for
    tags: the CSV only knows the playlist's spelling of the song and carries no
    explicit flag at all, which is why 20/54 measured explicit tracks had no
    advisory tag.  Every field is read with ``getattr`` because the resolver may
    not supply it (older resolver builds, local-only installs); when it is
    missing or empty the CSV row's value is used.

    ``explicit`` follows the contract exactly: the resolved value wins whenever it
    is not ``None``, otherwise the row's rating is kept (which may itself be
    ``None`` = "not stated", leaving the file unrated rather than calling it
    clean).
    """
    title = getattr(resolved, "catalogue_title", "") or track.title
    album = getattr(resolved, "catalogue_album", "") or track.album
    artist = getattr(resolved, "catalogue_artist", "") or track.artist
    explicit = getattr(resolved, "explicit", None)
    if explicit is None:
        explicit = track.explicit
    return title, album, artist, explicit


def _duplicate_result(track: Track, path: Path) -> TrackResult:
    return TrackResult(
        row_index=track.row_index,
        label=track.label(),
        status="duplicate",
        output_path=str(path),
        provenance="duplicate",
        confidence=1.0,
        explicit=track.explicit,
    )


def _find_existing(
    index: SongIndex,
    keys: Iterable[str],
    duration: Optional[float] = None,
) -> Optional[Path]:
    """First indexed file matching one of *keys* (and the length, when given)."""
    if index is None:
        return None
    for key in keys:
        if not key:
            continue
        hit = index.find(key, duration)
        if hit is not None:
            path = Path(hit.path)
            if path.is_file():
                return path
    return None


def _index_keys(track_key: str, catalogue_key: str) -> List[str]:
    keys = [track_key]
    if catalogue_key and catalogue_key != track_key:
        keys.append(catalogue_key)
    return keys


def process_track(
    track: Track,
    resolver: Resolver,
    preset: Preset,
    output_root: str | Path,
    cover_path: Optional[str | Path] = None,
    index: Optional[SongIndex] = None,
) -> TrackResult:
    """Process one track; never raises — failures are captured in the result.

    The :class:`SongIndex` is always consulted first.  That is what makes a
    re-run (of the same batch, or of the whole library) add **zero** new files:
    an existing copy is reported as ``duplicate`` and its path is reused instead
    of encoding another ``(2)`` copy.  Within one run, later rows of the same
    song also hit the index.

    Tags *and* the destination tree are built from the resolved file's catalogue
    metadata (``catalogue_title`` / ``catalogue_album`` / ``catalogue_artist`` /
    ``explicit``) with the CSV row as the fallback, so an explicit release gets
    its advisory tag even though the playlist CSV has no explicit column, and a
    song lands in ``Artist/Catalogue Album/`` instead of ``Artist/Unknown Album``.
    An unresolved row reports what actually happened (see
    :func:`unresolved_reason`) instead of always blaming disabled downloads.
    """
    output_root = Path(output_root)
    try:
        if index is None:
            # No index was handed in (single-track call): still check the output
            # tree, because a rerun must never add a second copy of a song.
            index = SongIndex().scan(output_root)

        track_key = song_key(track.artist, track.title)
        existing = _find_existing(index, [track_key])
        if existing is not None:
            return _duplicate_result(track, existing)

        resolved = resolver.resolve(track)
        if resolved is None:
            return TrackResult(
                row_index=track.row_index,
                label=track.label(),
                status="failed",
                error=unresolved_reason(resolver),
            )

        title, album, artist, explicit = catalogue_metadata(track, resolved)
        catalogue_key = song_key(artist, title)
        source_duration = read_duration(getattr(resolved, "path", "") or "")
        # A row whose CSV title differs from the catalogue title (e.g. the
        # importer kept a "Song (Official Video)" spelling) must still match the
        # file an earlier run wrote under the catalogue identity.
        existing = _find_existing(
            index, _index_keys(track_key, catalogue_key)[1:], duration=source_duration
        )
        if existing is not None:
            return _duplicate_result(track, existing)

        # The tree follows the same catalogue values as the tags, so a file's
        # folder always matches its TALB/TIT2/TPE1 (the manifest has no album
        # column, so the raw row landed every song in "Unknown Album").
        dest = unique_path(
            output_root,
            relative_path(track, preset, title=title, album=album, artist=artist),
        )
        transcode(resolved.path, dest, preset)
        tag_file(
            dest,
            title=title,
            artist=artist,
            album=album,
            track_number=track.track_number,
            year=track.year,
            cover_path=cover_path,
            tag_format=preset.tag_format,
            explicit=explicit,
        )
        for key in _index_keys(track_key, catalogue_key):
            index.add(dest, key=key, duration=read_duration(dest))
        return TrackResult(
            row_index=track.row_index,
            label=track.label(),
            status="completed",
            output_path=str(dest),
            provenance=resolved.provenance,
            confidence=resolved.confidence,
            explicit=explicit,
        )
    except Exception as exc:  # noqa: BLE001 - one bad track must not kill the batch
        return TrackResult(
            row_index=track.row_index,
            label=track.label(),
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def process_batch(
    tracks: Iterable[Track],
    resolver: Resolver,
    preset: Preset,
    output_root: str | Path,
    on_progress: Optional[ProgressCb] = None,
    index: Optional[SongIndex] = None,
) -> List[TrackResult]:
    """Process every row, sharing one index so duplicates collapse across rows.

    The index is seeded from whatever is already in *output_root*, so running the
    same batch a second time creates no new files at all.
    """
    output_root = Path(output_root)
    if index is None:
        index = SongIndex().scan(output_root)
    results: List[TrackResult] = []
    for track in tracks:
        result = process_track(track, resolver, preset, output_root, None, index)
        results.append(result)
        if on_progress:
            on_progress(result)
    return results
