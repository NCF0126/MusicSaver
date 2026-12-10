"""Source-quality scoring: prefer the official studio song over a music video.

A YouTube "music video" is not the record: it is routinely a clean edit, and it
often carries picture-specific sound design (intros, gunshots, dialogue, skits)
that are not part of the song.  The head unit should get the official album
audio.  This module scores a candidate source (a search result, a local file
name, its tags) so that:

* official catalogue audio ("Artist - Topic" channels / "Provided to YouTube
  by …" auto-generated releases) is preferred;
* explicit uploads win over clean/radio edits when the track is explicit;
* clean/edited uploads win when the track is explicitly the clean version;
* music-video, visualiser and lyric-video uploads are penalised;
* covers, karaoke, instrumentals and nightcore edits are penalised hard.

The score is deliberately a bounded bonus/penalty so it can be added to a
title-similarity score without ever overpowering an exact metadata match.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional

from .text import normalize

# Official *video* markers.  "Lyric video" counts: it is a video upload whose
# audio is usually fine, but official audio is still the safer choice.
VIDEO_RE = re.compile(
    r"\b(?:official\s+(?:music\s+)?video|music\s+video|video\s+version"
    r"|visuali[sz]er|lyric\s+video|lyrics\s+video|performance\s+video"
    r"|dance\s+practice|behind\s+the\s+scenes|short\s+film|m/?v)\b",
    re.IGNORECASE,
)

# Official *audio* markers (and the YouTube auto-generated release blurb).
AUDIO_RE = re.compile(
    r"\b(?:official\s+audio|audio\s+only|album\s+version|audio)\b"
    r"|provided\s+to\s+youtube\s+by|auto-generated\s+by\s+youtube",
    re.IGNORECASE,
)

CATALOGUE_RE = re.compile(
    r"\bprovided\s+to\s+youtube\s+by\b|\bauto-generated\s+by\s+youtube\b",
    re.IGNORECASE,
)

# Strict "this is the official audio" marker, for provenance classification.
# A bare "audio"/"HQ audio" title is a user re-upload, not the catalogue.
OFFICIAL_AUDIO_RE = re.compile(
    r"\bofficial\s+audio\b|\baudio\s+only\b"
    r"|\bprovided\s+to\s+youtube\s+by\b|\bauto-generated\s+by\s+youtube\b",
    re.IGNORECASE,
)

CLEAN_RE = re.compile(
    r"\b(?:clean(?:\s+version)?|radio\s+(?:edit|version)|edited(?:\s+version)?"
    r"|censored|family\s+friendly|kidz\s+bop)\b",
    re.IGNORECASE,
)

EXPLICIT_RE = re.compile(
    r"\b(?:explicit|uncensored|dirty\s+version|unrated)\b", re.IGNORECASE
)

NON_STUDIO_RE = re.compile(
    r"\b(?:cover|karaoke|instrumental|nightcore|8d|reaction|tutorial|remake"
    r"|sped\s+up|slowed(?:\s+down)?)\b",
    re.IGNORECASE,
)

LIVE_RE = re.compile(r"\b(?:live\s+(?:at|from|in)\b|live\s+version|concert)", re.IGNORECASE)

REMIX_RE = re.compile(r"\b(?:remix|re-?mix|bootleg|mashup)\b", re.IGNORECASE)


def media_duration(path: str | Path) -> Optional[float]:
    """Best-effort duration of a local audio file, in seconds.

    Mutagen parses headers only (no decoding), which is cheap enough to gate a
    local-library candidate against its catalogue duration.  Any unreadable or
    unsupported file simply yields None: the caller then keeps its old
    behaviour instead of guessing.
    """
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path))
        if audio is not None:
            info = getattr(audio, "info", None)
            length = getattr(info, "length", None)
            if length:
                return float(length)
    except Exception:  # noqa: BLE001 - a broken header must not break resolution
        return None
    return None


def is_video_rip(*texts: Optional[str]) -> bool:
    """True when the text looks like a music-video upload rather than the record."""
    haystack = " ".join(str(t) for t in texts if t)
    return bool(VIDEO_RE.search(haystack))


def non_studio_marker(*texts: Optional[str]) -> bool:
    """True when the text names a cover/karaoke/instrumental/edited take.

    This is a *hard* signal (used to reject candidates), unlike the softer
    scoring in :func:`source_quality`.
    """
    haystack = " ".join(str(t) for t in texts if t)
    return bool(NON_STUDIO_RE.search(haystack))


def clean_marker(*texts: Optional[str]) -> bool:
    """True when the text says clean / radio edit / censored."""
    haystack = " ".join(str(t) for t in texts if t)
    return bool(CLEAN_RE.search(haystack))


def explicit_marker(*texts: Optional[str]) -> bool:
    """True when the text says explicit / uncensored / dirty."""
    haystack = " ".join(str(t) for t in texts if t)
    return bool(EXPLICIT_RE.search(haystack))


def classify_source(
    *texts: Optional[str],
    uploader: str = "",
    description: str = "",
    music: bool = False,
    artist_owned: bool = False,
) -> str:
    """Classify a candidate as ``official_audio``/``official_video``/``user_video``.

    Official means the catalogue/label upload: a Topic channel, a
    "Provided to YouTube by" release, an "official audio/video" marker, or a
    YouTube-Music result uploaded by the artist's own channel
    (``artist_owned``).  A YouTube-Music result from some unrelated channel
    (e.g. a lyrics/aggregator channel) is **not** official.
    """
    haystack = " ".join(str(t) for t in texts if t)
    text_all = " ".join([haystack, str(uploader or ""), str(description or "")])
    video = bool(VIDEO_RE.search(haystack))
    official_channel = (
        topic_channel(uploader) or artist_owned or bool(CATALOGUE_RE.search(text_all))
    )
    audio_marker = bool(OFFICIAL_AUDIO_RE.search(text_all))

    if video:
        return "official_video" if official_channel else "user_video"
    if music and official_channel:
        return "official_audio"
    if official_channel or audio_marker:
        return "official_audio"
    return "user_video"


def is_official_audio(
    *texts: Optional[str], uploader: str = "", description: str = ""
) -> bool:
    """True for official album audio (Topic channels / label-provided audio)."""
    channel = normalize(uploader or "")
    if channel.endswith("topic"):
        return True
    haystack = " ".join([str(t) for t in texts if t] + [uploader or "", description or ""])
    return bool(CATALOGUE_RE.search(haystack)) or bool(AUDIO_RE.search(haystack))


def topic_channel(uploader: Optional[str]) -> bool:
    """True when *uploader* is an auto-generated ``Artist - Topic`` channel."""
    return normalize(uploader or "").endswith("topic")


def source_quality(
    texts: Iterable[Optional[str]] = (),
    *,
    uploader: str = "",
    description: str = "",
    explicit: Optional[bool] = None,
    track_title: str = "",
) -> float:
    """A bounded bonus/penalty for a candidate source.

    Positive means "this is the official record"; negative means "this is a
    music-video rip or an edit".  ``explicit`` is the *wanted* rating (None when
    unknown): when known, clean and explicit uploads are steered toward it.
    """
    parts = [str(t) for t in texts if t]
    haystack = " ".join(parts)
    text_all = " ".join([haystack, uploader or "", description or ""])

    bonus = 0.0

    official = topic_channel(uploader) or bool(CATALOGUE_RE.search(text_all))
    if official:
        bonus += 0.40
    elif AUDIO_RE.search(text_all):
        bonus += 0.18

    if VIDEO_RE.search(haystack):
        bonus -= 0.55

    if NON_STUDIO_RE.search(haystack):
        bonus -= 0.60
    elif LIVE_RE.search(haystack):
        bonus -= 0.25

    if REMIX_RE.search(haystack) and "remix" not in normalize(track_title):
        bonus -= 0.25

    has_clean = bool(CLEAN_RE.search(haystack))
    has_explicit = bool(EXPLICIT_RE.search(haystack))
    if explicit is True:
        if has_clean:
            bonus -= 0.70
        if has_explicit:
            bonus += 0.30
    elif explicit is False:
        if has_explicit:
            bonus -= 0.50
        if has_clean:
            bonus += 0.10
    else:
        # Unknown: the user wants explicit music, so an uncensored upload is a
        # safer default than a radio edit, but the difference stays small.
        if has_clean:
            bonus -= 0.08
        if has_explicit:
            bonus += 0.05

    return max(-1.0, min(1.0, bonus))
