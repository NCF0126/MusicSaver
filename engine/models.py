"""Core data models shared across the engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Track:
    """One row of the input CSV, normalized."""

    title: str
    artist: str
    album: str = ""
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    year: Optional[str] = None
    source_ref: Optional[str] = None  # e.g. a Spotify track id
    row_index: int = 0
    features: List[str] = field(default_factory=list)
    # Advisory rating. None means "not stated" (the app may still infer it from
    # online metadata); True/False are written into the file's advisory tags.
    explicit: Optional[bool] = None

    def label(self) -> str:
        """Human-readable 'artist - title' label used for matching/download."""
        return f"{self.artist} - {self.title}".strip()


@dataclass
class ResolvedFile:
    """A concrete audio file that satisfies a Track."""

    path: str
    provenance: str  # "local" | "download"
    confidence: float = 1.0
    # How much this source looks like the official record rather than a
    # music-video rip (see engine.source.source_quality).
    source_quality: float = 0.0
    # Catalogue truth (Deezer) for this recording, when a confident match was
    # found. The tagging stage uses it so the file says "Nevermind", not the
    # name of some YouTube video. Empty/None means "no catalogue match".
    catalogue_title: str = ""
    catalogue_album: str = ""
    catalogue_artist: str = ""
    explicit: Optional[bool] = None
    catalogue_duration: Optional[float] = None
    # Where the audio came from: "official_audio" | "official_video" |
    # "user_video" | "local" ("" when unknown).
    source_kind: str = ""


@dataclass
class TrackResult:
    """Outcome of processing one Track end-to-end."""

    row_index: int
    label: str
    status: str  # "completed" | "failed" | "skipped"
    output_path: Optional[str] = None
    provenance: Optional[str] = None
    confidence: float = 0.0
    error: Optional[str] = None
    usb_path: Optional[str] = None
    usb_error: Optional[str] = None
    explicit: Optional[bool] = None

    def to_dict(self) -> dict:
        return {
            "row_index": self.row_index,
            "label": self.label,
            "status": self.status,
            "output_path": self.output_path,
            "provenance": self.provenance,
            "confidence": round(self.confidence, 3),
            "error": self.error,
            "usb_path": self.usb_path,
            "usb_error": self.usb_error,
            "explicit": self.explicit,
        }
