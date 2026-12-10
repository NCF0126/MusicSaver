"""Resolve a Track to a concrete audio file: official local audio, then download.

The local library is often full of YouTube rips.  A music video is not the
record — it can be the clean edit, it can carry video-only sound effects, and a
"full album" upload can be minutes longer than the song — so a local file is
measured against the Deezer catalogue before it may win:

* a local file whose duration does not match the catalogue recording is a video
  rip and is never returned (with downloads enabled the official audio is
  fetched instead; with downloads disabled the track is reported unresolved);
* a cover/karaoke/instrumental file is not the record either;
* a clean-tagged file cannot satisfy an explicit release.

When no catalogue match exists, the historical matching heuristics are kept.
Every resolved file carries the catalogue truth (title/album/artist/explicit/
duration) and the acquisition ``source_kind`` for the tagging stage.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import List, Optional

from .download import download_track_info
from .enrich import MetadataLookup, TrackMetadata, duration_matches
from .models import ResolvedFile, Track
from .source import clean_marker, media_duration, non_studio_marker, source_quality
from .tagger import read_explicit, read_tags
from .text import normalize

log = logging.getLogger("musicsaver.resolver")

AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".wma", ".ogg", ".opus", ".aac", ".alac"}

DEFAULT_STAGING_DIR = "/tmp/musicsaver-staging"

# A local candidate whose source quality is below this is a video rip (or a
# cover/live edit) and should not win over an official download.
VIDEO_RIP_QUALITY = -0.20


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _explicit_adjust(wanted: Optional[bool], found: Optional[bool]) -> float:
    """Small nudge towards the requested advisory rating."""
    if wanted is None or found is None:
        return 0.0
    return 0.15 if wanted == found else -0.30


@dataclass
class _Candidate:
    path: Path
    stem_norm: str
    tag_norm: str
    tag_title: str
    tag_artist: str
    tag_album: str
    explicit: Optional[bool] = None
    quality: float = 0.0

    def texts(self) -> List[str]:
        return [self.path.stem, self.tag_title, self.tag_album]


class LocalLibrary:
    """Index of audio files under a directory, scored against CSV rows."""

    def __init__(self, root: str | Path, threshold: float = 0.60):
        self.root = Path(root)
        self.threshold = threshold
        self.candidates: List[_Candidate] = []
        self._index()

    def _index(self) -> None:
        if not self.root.is_dir():
            return
        for p in self.root.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                continue
            stem_norm = normalize(p.stem)
            tags = read_tags(p)
            tag_title = tags.get("title", "")
            tag_artist = tags.get("artist", "")
            tag_album = tags.get("album", "")
            tag_norm = normalize(f"{tag_title} {tag_artist}".strip())
            quality = source_quality(
                [p.stem, tag_title, tag_album],
                uploader=tag_artist,
            )
            self.candidates.append(
                _Candidate(
                    path=p,
                    stem_norm=stem_norm,
                    tag_norm=tag_norm,
                    tag_title=tag_title,
                    tag_artist=tag_artist,
                    tag_album=tag_album,
                    explicit=read_explicit(p),
                    quality=quality,
                )
            )

    @property
    def size(self) -> int:
        return len(self.candidates)

    def _acceptable(
        self,
        track: Track,
        cand: _Candidate,
        catalogue: Optional[TrackMetadata],
        wanted_explicit: Optional[bool],
    ) -> bool:
        """Apply the catalogue gates that turn a "match" into a real recording."""
        if wanted_explicit is True:
            # A file known to be the clean edit cannot stand in for an explicit
            # release (a Requested "(Clean)" title is handled by wanted_explicit
            # being False, see engine.download.wanted_explicit).
            if cand.explicit is False:
                return False
            if clean_marker(*cand.texts()) and not clean_marker(track.title):
                return False
        if catalogue is None:
            # No catalogue match: keep the historical local behaviour.
            return True
        if non_studio_marker(*cand.texts()) and not non_studio_marker(track.title):
            return False
        if catalogue.duration:
            found = media_duration(cand.path)
            if found is not None and not duration_matches(found, catalogue.duration):
                log.info(
                    "local file rejected as a video rip (%s): %.1fs vs catalogue %.1fs",
                    cand.path,
                    found,
                    catalogue.duration,
                )
                return False
        return True

    def best_match(
        self,
        track: Track,
        catalogue: Optional[TrackMetadata] = None,
        wanted_explicit: Optional[bool] = None,
    ) -> Optional[ResolvedFile]:
        """Best local file for *track*, or None.

        ``catalogue`` (Deezer metadata) enables the duration/version gates;
        ``wanted_explicit`` defaults to the CSV row's rating.
        """
        want_title = normalize(track.title)
        want_artist = normalize(track.artist)
        want_full = normalize(f"{track.title} {track.artist}")
        title_tokens = [t for t in want_title.split() if len(t) > 2]
        if not want_full:
            return None

        wanted = wanted_explicit if wanted_explicit is not None else track.explicit
        scored = []
        for cand in self.candidates:
            # Cheap prefilter: at least one meaningful title token must appear.
            haystack = f"{cand.stem_norm} {cand.tag_norm}"
            if title_tokens and not any(tok in haystack for tok in title_tokens):
                continue

            score = max(
                _similarity(want_full, cand.stem_norm),
                _similarity(want_full, cand.tag_norm),
            )
            if want_title and want_title in haystack:
                score = min(1.0, score + 0.15)
            if want_artist and want_artist in haystack:
                score = min(1.0, score + 0.10)
            # Official audio beats a music-video rip; explicit beats clean when
            # the row asks for explicit (and vice versa).
            score += 0.30 * cand.quality
            score += _explicit_adjust(wanted, cand.explicit)
            if score >= self.threshold:
                scored.append((score, cand))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        for score, cand in scored:
            if not self._acceptable(track, cand, catalogue, wanted):
                continue
            return ResolvedFile(
                path=str(cand.path),
                provenance="local",
                confidence=min(1.0, score),
                source_quality=cand.quality,
                source_kind="local",
            )
        return None


@dataclass
class Resolver:
    source_dir: Optional[str | Path] = None
    threshold: float = 0.60
    enable_download: bool = False
    staging_dir: str | Path = DEFAULT_STAGING_DIR
    rotator: object = None  # optional VPN controller with rotate() -> bool
    # Browser name (e.g. "firefox") or cookie-file path used for age-gated
    # videos; see engine.download.download_track.
    cookies: object = None
    # Ask the downloader for the official song when the only local match is a
    # music-video rip (or an explicit row only matched a clean file).
    prefer_official_audio: bool = True
    # Accept a verified user upload (right artist/title/duration) when no
    # official source exists.  Off by default; the finish runner enables it
    # only for retrying tracks the strict pass could not resolve.
    allow_user_uploads: bool = False
    # MetadataLookup-compatible catalogue source.  None creates the default
    # Deezer lookup lazily (respects MUSICSAVER_METADATA=off).
    lookup: object = None
    enable_metadata: bool = True
    _library: Optional[LocalLibrary] = field(default=None, init=False, repr=False)
    _catalogue_lookup: object = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._library = None

    @property
    def library(self) -> LocalLibrary:
        if self._library is None:
            if not self.source_dir:
                self._library = LocalLibrary(Path("/nonexistent"), self.threshold)
            else:
                self._library = LocalLibrary(self.source_dir, self.threshold)
        return self._library

    # ------------------------------------------------------------- catalogue
    def _catalogue_metadata(self, track: Track) -> Optional[TrackMetadata]:
        """Deezer truth for *track* (None when offline/unknown/disabled)."""
        if not self.enable_metadata:
            return None
        lookup = self.lookup
        if lookup is None:
            if self._catalogue_lookup is None:
                try:
                    self._catalogue_lookup = MetadataLookup()
                except Exception:  # noqa: BLE001 - metadata is optional
                    return None
            lookup = self._catalogue_lookup
        try:
            return lookup.lookup_track(track)
        except Exception:  # noqa: BLE001 - metadata must never break resolution
            log.debug("catalogue lookup failed for %s", track.label(), exc_info=True)
            return None

    @staticmethod
    def _apply_catalogue(
        resolved: ResolvedFile, metadata: Optional[TrackMetadata]
    ) -> ResolvedFile:
        if metadata is None:
            # No confident catalogue match: fall back to empty/None, never guess.
            return resolved
        resolved.catalogue_title = metadata.title or ""
        resolved.catalogue_album = metadata.album or ""
        resolved.catalogue_artist = metadata.artist or ""
        resolved.catalogue_duration = metadata.duration
        resolved.explicit = metadata.explicit
        return resolved

    # --------------------------------------------------------------- resolve
    def _download(
        self, track: Track, metadata: Optional[TrackMetadata] = None
    ) -> Optional[ResolvedFile]:
        info = download_track_info(
            track,
            self.staging_dir,
            rotator=self.rotator,
            cookies=self.cookies,
            catalogue=metadata,
            allow_user_uploads=self.allow_user_uploads,
        )
        if not info:
            return None
        resolved = ResolvedFile(
            path=str(info["path"]),
            provenance="download",
            confidence=float(info.get("confidence", 1.0)),
            source_quality=float(info.get("source_quality", 0.0)),
            source_kind=str(info.get("source_kind") or ""),
        )
        return self._apply_catalogue(resolved, metadata)

    def resolve(self, track: Track) -> Optional[ResolvedFile]:
        metadata = self._catalogue_metadata(track)
        wanted = (
            metadata.explicit
            if metadata is not None and metadata.explicit is not None
            else track.explicit
        )
        hit = self.library.best_match(
            track, catalogue=metadata, wanted_explicit=wanted
        )
        if hit is not None:
            self._apply_catalogue(hit, metadata)
            needs_official = (
                hit.source_quality < VIDEO_RIP_QUALITY
                or (wanted is True and hit.explicit is not True)
            )
            if self.enable_download and self.prefer_official_audio and needs_official:
                downloaded = self._download(track, metadata)
                if downloaded is not None:
                    return downloaded
                # Never silently hand back a file known to be clean for an
                # explicit release: unresolved is the honest answer.
                if wanted is True and hit.explicit is False:
                    return None
                return hit
            return hit
        if not self.enable_download:
            return None
        return self._download(track, metadata)
