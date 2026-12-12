"""In-app audio downloader: YouTube search + yt-dlp.

spotdl 4.5.2 is the reference for the *approach* (search a music catalogue,
match by metadata, pull the audio-only stream). This module does it directly
with yt-dlp so there is no subprocess, no "newest file by mtime" guess, no
dependence on spotdl's CLI quirks, and every result is a concrete path.

Resilience notes
----------------
YouTube periodically breaks a given extraction "client" (the web client is the
usual casualty) and rate-limits or bot-checks an IP. A download therefore:

1. tries a PO-token-friendly client set first (the default client set minus
   ``tv``), then a small fallback chain of alternative clients;
2. treats a known block/bot-check error as retryable, and can hand off to an
   optional ``rotator`` (a VPN controller with a ``rotate() -> bool`` method)
   to change the egress IP before one final pass.

The rotator is optional; without it the fallback chain still applies.

PO tokens
---------
YouTube's bot wall needs a PO token for the extraction client. When the
``bgutil-ytdlp-pot-provider`` plugin and its local HTTP provider are available,
every extraction is handed the provider URL (``BGUTIL_BASE_URL``). The client
order matters: ``default`` minus ``tv`` is the combination that currently gets
a token and returns audio, while ``web`` crashes inside yt-dlp and ``tv`` fails
the token flow. A candidate that exposes only video streams (label uploads /
SABR experiments) is a bad *candidate*: the download loop skips it instead of
failing the whole track.

Age gates are different
-----------------------
"Sign in to confirm your age" is an *account* restriction, not an IP/rate-limit
block: every player client returns it, and changing the egress IP cannot help.
Only a signed-in session can, so an age error fails fast (no client chain, no
VPN rotation) and either retries once with the configured cookies
(``cookiesfrombrowser`` / ``cookiefile``) or raises ``AgeRestrictedError``.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import urllib.parse
from difflib import SequenceMatcher
from pathlib import Path
from typing import List, Optional

from .enrich import (
    TrackMetadata,
    artists_match,
    duration_matches,
    primary_artist,
    take_kind,
)
from .models import Track
from .source import (
    classify_source,
    clean_marker,
    media_duration,
    non_studio_marker,
    source_quality,
)
from .text import clean_title, normalize

log = logging.getLogger("musicsaver.download")

try:  # pragma: no cover - exercised when yt-dlp is present
    import yt_dlp
except ImportError:  # pragma: no cover
    yt_dlp = None

AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".webm", ".ogg", ".flac", ".aac", ".wav"}

# A song is rarely shorter than 45 s or longer than 20 min as a single video.
MIN_SECONDS = 45
MAX_SECONDS = 1200

SEARCH_LIMIT = 8
MIN_SCORE = 0.62
# Flat YouTube-Music results carry no uploader/duration, so the best few are
# resolved to full metadata before scoring. Kept small: each costs one request.
MUSIC_DETAIL_FETCH = 3

# Player clients tried in order. The first is the *default* set minus ``tv``:
# with the bgutil PO-token provider running, that is the only combination that
# currently survives YouTube's bot wall and yields audio. A bare default set
# ("Sign in to confirm you're not a bot") and ``tv`` (fails the token flow) do
# not, ``web`` crashes inside yt-dlp ("cannot access local variable
# 'new_player_ytcfg'"), and ``mweb`` exposes only SABR video for some uploads.
CLIENT_FALLBACKS = ("default,-tv", "web_safari", "mweb", "android", "ios")

# The bgutil-ytdlp-pot-provider plugin fetches PO tokens from this HTTP
# provider. It must be passed on every YouTube extraction, otherwise the
# default client is bot-checked. Override with BGUTIL_BASE_URL; on a machine
# without the container the string is inert (the plugin is simply not loaded).
BGUTIL_BASE_URL = os.environ.get("BGUTIL_BASE_URL", "http://127.0.0.1:4416")

# Errors that indicate YouTube refused the request rather than a bad match.
# Bot checks / rate limits / SABR are IP- or client-side: rotating the egress
# IP and/or changing the player client can genuinely help. Age gates are NOT
# listed here on purpose -- see _AGE_RE and is_age_error().
# "requested format is not available" also matches _BLOCK_RE, but
# is_no_audio_format_error() is checked first: that is a candidate problem
# (label upload / SABR exposing only video), not a client problem.
_BLOCK_RE = re.compile(
    r"(page needs to be reloaded"
    r"|not a bot"
    r"|http error 403"
    r"|too many requests"
    r"|\b429\b"
    r"|sabr"
    r"|requested format is not available"
    r"|player response)",
    re.IGNORECASE,
)

# "Sign in to confirm your age" / "... age-restricted ..." -- only cookies help.
_AGE_RE = re.compile(
    r"(sign in to confirm your age"
    r"|confirm your age"
    r"|age[- ]?restricted)",
    re.IGNORECASE,
)

# A candidate that exposes only video streams (the label-upload / SABR case)
# has no audio-only format to select. That is a bad *candidate*, not a failed
# track: the download loop skips it and moves on.
_NO_AUDIO_FORMAT_RE = re.compile(
    r"(requested format is not available"
    r"|no audio formats? found"
    r"|no video formats? found"
    r"|no formats found)",
    re.IGNORECASE,
)

# What the user has to do when YouTube demands a signed-in session.
AGE_HINT = (
    "This track is age-restricted, so YouTube requires a signed-in session "
    "(no player client or VPN rotation can bypass an age gate). Log in to "
    "Firefox -- or export cookies.txt from a signed-in browser -- and set "
    "MUSICSAVER_COOKIES_BROWSER=firefox (the default) or "
    "MUSICSAVER_COOKIES=/path/to/cookies.txt, then retry."
)


class DownloadError(RuntimeError):
    """A hard failure (yt-dlp missing, network error, extraction failure)."""


class AgeRestrictedError(DownloadError):
    """YouTube answered with an age gate: a logged-in session (cookies) is required."""


class NoAudioFormatError(DownloadError):
    """The candidate has no audio-only stream: skip it, do not fail the track."""


def is_block_error(exc: BaseException) -> bool:
    """True when an extraction error looks like a block/rate-limit signal.

    Age gates are deliberately excluded: they are an account restriction, so
    rotating the IP or switching player clients cannot fix them.
    """
    return bool(_BLOCK_RE.search(str(exc)))


def is_no_audio_format_error(exc: BaseException) -> bool:
    """True when yt-dlp found the media but no audio-only format to select."""
    return bool(_NO_AUDIO_FORMAT_RE.search(str(exc)))


def is_age_error(exc: BaseException) -> bool:
    """True when an extraction error is YouTube's "confirm your age" gate."""
    return bool(_AGE_RE.search(str(exc)))


def _cookie_opts(cookies) -> dict:
    """Map a cookies setting to yt-dlp options.

    ``cookies`` is either a browser name (``"firefox"`` -> read that browser's
    profile) or a path to a Netscape cookie export (``cookiefile``).
    """
    if cookies is None or cookies == "":
        return {}
    if isinstance(cookies, os.PathLike):
        return {"cookiefile": str(cookies)}
    if not isinstance(cookies, str):
        return {}
    value = cookies.strip()
    if not value:
        return {}
    looks_like_path = (
        os.sep in value
        or (os.altsep is not None and os.altsep in value)
        or "\\" in value
        or value.endswith((".txt", ".cookie", ".cookies"))
        or os.path.exists(value)
    )
    if looks_like_path:
        return {"cookiefile": value}
    return {"cookiesfrombrowser": (value,)}


def _js_runtime() -> Optional[dict]:
    """Use Node.js for YouTube's JS challenges when it is on PATH."""
    node = shutil.which("node")
    if not node:
        return None
    return {"node": {"path": node}}


def _tokens(text: str) -> set[str]:
    return {t for t in normalize(text).split() if len(t) > 1}


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def wanted_explicit(
    track: Track, catalogue: Optional[TrackMetadata] = None
) -> Optional[bool]:
    """The advisory rating acquisition should target.

    Deezer is the truth ("explicit_lyrics", including the album-level
    fallback); the CSV rating is only a fallback because the exports this app
    consumes carry no explicit column.
    """
    if clean_marker(track.title):
        # The requested title itself names the clean edit.
        return False
    if catalogue is not None and catalogue.explicit is not None:
        return catalogue.explicit
    return track.explicit


def _candidate_artist_names(cand: dict) -> List[str]:
    """Every artist identity a search candidate exposes, strongest first."""
    names: List[str] = []
    for key in ("artist", "creator", "channel", "uploader"):
        value = str(cand.get(key) or "").strip()
        if value:
            names.append(value)
    # A plain YouTube title is usually "Artist - Song".
    raw_title = str(cand.get("title") or "")
    match = re.match(r"^\s*(.+?)\s+[-–—]\s+\S", raw_title)
    if match:
        names.append(match.group(1).strip())
    return names


def _candidate_artist_ok(track: Track, cand: dict) -> bool:
    """True when the candidate is credited to the requested (primary) artist.

    A Topic channel is not proof: Kylesa's cover of "Come As You Are" and
    Tiffany's cover of "Edge of Seventeen" both live on Topic channels.  The
    candidate's own catalogue artist wins when present; otherwise its uploader
    or "Artist - Title" prefix must match.
    """
    if not track.artist:
        return True
    catalogue_artist = str(cand.get("artist") or "").strip()
    if catalogue_artist:
        return artists_match(track.artist, catalogue_artist)
    names = _candidate_artist_names(cand)
    if not names:
        # Flat search results can omit artist metadata; the detailed resolve
        # (and the download itself) still guard duration/explicit.
        return True
    return any(artists_match(track.artist, name) for name in names)


def _candidate_source_kind(track: Track, cand: dict) -> str:
    """Classify a candidate's provenance (official audio/video vs user upload)."""
    uploader = str(cand.get("uploader") or cand.get("channel") or "")
    description = str(cand.get("description") or "")
    return classify_source(
        str(cand.get("title") or ""),
        description,
        uploader=uploader,
        description=description,
        music=bool(cand.get("music")),
        artist_owned=artists_match(track.artist, uploader) if uploader else False,
    )


# With a Deezer catalogue match we know the official record exists, so an
# unofficial YouTube upload is a rip; official sources win, in this order.
_SOURCE_TIER = {"official_audio": 2, "official_video": 1, "user_video": 0}


def score_candidate(
    track: Track,
    cand: dict,
    catalogue: Optional[TrackMetadata] = None,
    allow_user_uploads: bool = False,
) -> float:
    """Score a search candidate against a CSV row (higher is better).

    Returns 0.0 - a hard "unacceptable" - for a cover/karaoke/instrumental, an
    upload credited to a different artist (even on a Topic channel), a duration
    that contradicts the catalogue (video rip / long intro / sound effects), or
    a clean edit when the catalogue release is explicit.

    Otherwise the title/artist match dominates; on top of it the *source* is
    scored so the official album audio wins over a music video.
    """
    wanted = wanted_explicit(track, catalogue)

    raw_title = (cand.get("title") or "").strip()
    title = clean_title(raw_title) or raw_title
    description = cand.get("description") or ""
    uploader = cand.get("uploader") or cand.get("channel") or ""
    duration = cand.get("duration")

    seconds: Optional[float] = None
    if duration is not None:
        try:
            seconds = float(duration)
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None and not (MIN_SECONDS <= seconds <= MAX_SECONDS):
            return 0.0

    # Catalogue duration is the truth.  Without it, keep the band guard above
    # and let source_quality prefer official audio; never fabricate a match.
    if catalogue is not None and seconds is not None:
        if not duration_matches(seconds, catalogue.duration):
            return 0.0

    if not _candidate_artist_ok(track, cand):
        return 0.0

    # A catalogue match proves an official release exists; only accept official
    # uploads then.  Unresolved is better than a user lyric/visualiser rip with
    # picture-specific intros and edits.
    if (
        catalogue is not None
        and not allow_user_uploads
        and _candidate_source_kind(track, cand) == "user_video"
    ):
        return 0.0

    # Covers/karaoke/instrumentals are never the record, no matter which
    # channel uploaded them.  The exception is a request that names the cover
    # itself ("Song (Acoustic Cover)"), where the marker is expected.
    if non_studio_marker(raw_title, description) and not non_studio_marker(track.title):
        return 0.0

    # Explicit release wanted: a clean/radio edit must not win.  If nothing else
    # exists the whole search is rejected and the track is reported unresolved
    # rather than silently saving the clean audio.
    if wanted is True and clean_marker(raw_title, description) and not clean_marker(track.title):
        return 0.0

    # A named take (Live/Remix/Rehearsal) is a different recording; it must be
    # the take the user asked for.  A live video whose duration happens to be
    # close to the album recording (Nirvana's "Come As You Are (Live)", 215 s vs
    # 218 s) is still the wrong version.
    wanted_take = take_kind(track.title, track.album)
    candidate_take = take_kind(raw_title, str(cand.get("album") or ""))
    if wanted_take != candidate_take:
        return 0.0

    want_title = clean_title(track.title) or track.title
    want_full = f"{track.artist} {want_title}".strip()

    # Candidate titles are usually "Artist - Title", so compare the full want
    # string directly. Prepending the uploader duplicates the artist and skews
    # the ratio, which is why the old approach preferred the wrong upload.
    score = max(_ratio(want_full, title), _ratio(want_title, title))

    want_tokens = _tokens(want_full)
    cand_tokens = _tokens(title)
    if want_tokens and cand_tokens:
        score += 0.25 * (len(want_tokens & cand_tokens) / len(want_tokens))

    artist = normalize(primary_artist(track.artist))
    if artist and artist in normalize(title):
        score += 0.10
    if artist and artist in normalize(uploader):
        score += 0.10

    # YouTube-Music/Topic results expose the real catalogue metadata; an exact
    # match there is much stronger evidence than a similar video title.
    catalog_track = str(cand.get("track") or "")
    if catalog_track and _ratio(want_title, catalog_track) >= 0.90:
        score += 0.35
    catalog_artist = str(cand.get("artist") or "")
    if catalog_artist and artists_match(track.artist, catalog_artist):
        score += 0.20

    score += source_quality(
        [raw_title, description],
        uploader=uploader,
        description=description,
        explicit=wanted,
        track_title=track.title,
    )
    return max(0.0, score)


def _base_opts(client: Optional[str], cookies=None) -> dict:
    opts: dict = {}
    runtime = _js_runtime()
    if runtime:
        opts["js_runtimes"] = runtime
    # Always hand the PO-token provider URL to the plugin; only the player
    # client is conditional on a client being requested.
    extractor_args: dict = {
        "youtubepot-bgutilhttp": {"base_url": [BGUTIL_BASE_URL]},
    }
    if client:
        # yt-dlp expects one token per list entry ("default", "-tv"), not the
        # CLI's comma-joined spelling ("default,-tv"): a comma inside a single
        # entry is treated as an unsupported client and silently dropped.
        extractor_args["youtube"] = {
            "player_client": [part.strip() for part in client.split(",") if part.strip()]
        }
    opts["extractor_args"] = extractor_args
    opts.update(_cookie_opts(cookies))
    return opts


def _search_opts(client: Optional[str], cookies=None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extract_flat": True,
        "skip_download": True,
    }
    opts.update(_base_opts(client, cookies))
    return opts


def _safe_rotate(rotator) -> bool:
    if rotator is None:
        return False
    try:
        return bool(rotator.rotate())
    except Exception:  # noqa: BLE001 - a rotation failure must not mask the download error
        return False


def _with_client_fallback(fn, rotator=None, cookies=None, cookie_fn=None):
    """Run ``fn(client)`` over the client chain with targeted recovery.

    - **Age gate** ("sign in to confirm your age"): never rotates the VPN and
      never burns the client chain -- an age restriction is tied to the account,
      not the IP. Without cookies it raises ``AgeRestrictedError`` on the first
      hit; with cookies the same client is retried exactly once through
      ``cookie_fn`` (which applies the cookies), then fails the same way.
    - **No audio-only format**: the candidate itself is unusable (label upload /
      SABR), so it is not a client problem: re-raise at once and let the
      download loop advance to the next candidate.
    - **Block/bot-check/rate-limit**: walks the chain, rotates the egress IP
      once when a rotator is available, and retries the chain a second time.
    - **Anything else**: re-raised immediately (a bad match or a genuine
      extraction bug must not silently consume the fallback chain).
    """
    last: Optional[BaseException] = None
    # Retry the failing client once via cookie_fn; a one-arg callback without a
    # cookie-aware variant still gets the single retry (just without cookies).
    cookie_retry = (cookie_fn or fn) if cookies else None
    cookie_retried = False
    for attempt in range(2):
        for client in CLIENT_FALLBACKS:
            try:
                return fn(client)
            except Exception as exc:  # noqa: BLE001 - yt-dlp raises many types
                last = exc
                if is_age_error(exc):
                    if cookie_retry is not None and not cookie_retried:
                        cookie_retried = True
                        try:
                            return cookie_retry(client)
                        except Exception as retry_exc:  # noqa: BLE001
                            raise AgeRestrictedError(
                                f"{AGE_HINT} (cookie retry failed: {retry_exc})"
                            ) from retry_exc
                    raise AgeRestrictedError(f"{AGE_HINT} (YouTube said: {exc})") from exc
                if is_no_audio_format_error(exc):
                    # The candidate, not the client, is at fault: do not burn
                    # the rest of the chain on it.
                    raise
                if not is_block_error(exc):
                    raise
        if attempt == 0 and _safe_rotate(rotator):
            continue
        break
    raise last if last is not None else DownloadError("download failed")


def _entry_to_candidate(entry: dict, *, music: bool = False) -> Optional[dict]:
    vid = entry.get("id")
    if not vid:
        return None
    url = entry.get("webpage_url") or entry.get("url")
    if not url or not str(url).startswith("http"):
        host = "https://music.youtube.com/watch?v=" if music else "https://www.youtube.com/watch?v="
        url = host + str(vid)
    return {
        "id": vid,
        "title": entry.get("title") or "",
        "uploader": entry.get("uploader") or entry.get("channel") or "",
        "duration": entry.get("duration"),
        "url": url,
        "music": music,
    }


def _music_candidates(
    track: Track, limit: int, client: Optional[str], cookies=None
) -> List[dict]:
    """Search YouTube Music first: its results are the official catalogue audio.

    YouTube Music's search page exposes the album recording and its real
    metadata (``track``/``artist``/``album``) — the exact opposite of a music
    video, which is frequently a clean, effect-laden edit. The flat search gives
    only titles/ids; the best few are resolved in ``_ranked_candidates``.
    """
    if yt_dlp is None:
        return []
    query = f"{track.artist} {track.title}"
    url = "https://music.youtube.com/search?q=" + urllib.parse.quote_plus(query)
    try:
        with yt_dlp.YoutubeDL(_search_opts(client, cookies)) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception as exc:  # noqa: BLE001 - YT Music is an optimisation, not a requirement
        # An age gate is an account restriction: every following search (and
        # player client) hits it too, so propagate it immediately instead of
        # burning the YouTube search and the whole client chain.
        if is_age_error(exc):
            raise AgeRestrictedError(f"{AGE_HINT} (YouTube said: {exc})") from exc
        return []
    out: List[dict] = []
    for entry in info.get("entries") or []:
        if not entry or entry.get("ie_key") != "Youtube":
            continue
        candidate = _entry_to_candidate(entry, music=True)
        if candidate is not None:
            out.append(candidate)
        if len(out) >= limit:
            break
    return out


def _youtube_candidates(
    track: Track, limit: int, client: Optional[str], cookies=None
) -> List[dict]:
    query = f"ytsearch{limit}:{track.artist} - {track.title}"
    with yt_dlp.YoutubeDL(_search_opts(client, cookies)) as ydl:
        info = ydl.extract_info(query, download=False) or {}
    out: List[dict] = []
    for entry in info.get("entries") or []:
        candidate = _entry_to_candidate(entry) if entry else None
        if candidate is not None:
            out.append(candidate)
    return out


def search_candidates(
    track: Track,
    limit: int = SEARCH_LIMIT,
    client: Optional[str] = None,
    cookies=None,
) -> List[dict]:
    """Return candidates from YouTube Music *and* YouTube.

    The regular YouTube search still matters for tracks that are not in the
    music catalogue (mixtapes, unreleased songs); its results carry uploader and
    duration, which the scoring uses.
    """
    if yt_dlp is None:
        raise DownloadError("yt-dlp is not installed")

    merged: List[dict] = []
    seen: set = set()
    for candidate in _music_candidates(track, limit, client, cookies):
        if candidate["id"] in seen:
            continue
        seen.add(candidate["id"])
        merged.append(candidate)

    youtube_error: Optional[BaseException] = None
    try:
        youtube = _youtube_candidates(track, limit, client, cookies)
    except Exception as exc:  # noqa: BLE001 - yt-dlp raises many types
        if is_age_error(exc):
            raise
        youtube = []
        youtube_error = exc

    for candidate in youtube:
        if candidate["id"] in seen:
            # Keep the detailed uploader/duration from the YouTube result.
            for existing in merged:
                if existing["id"] == candidate["id"]:
                    existing["uploader"] = candidate.get("uploader") or existing.get("uploader", "")
                    if candidate.get("duration") is not None:
                        existing["duration"] = candidate["duration"]
                    existing["title"] = existing.get("title") or candidate.get("title", "")
                    existing["url"] = candidate.get("url") or existing.get("url")
                    break
            continue
        seen.add(candidate["id"])
        merged.append(candidate)

    if not merged and youtube_error is not None:
        raise DownloadError(f"search failed: {youtube_error}") from youtube_error
    return merged


def _candidate_details(
    cand: dict, client: Optional[str], cookies=None
) -> dict:
    """Resolve a flat music-catalogue result to full metadata (no download)."""
    if yt_dlp is None:
        return {}
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    opts.update(_base_opts(client, cookies))
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(cand["url"], download=False) or {}
    except Exception:  # noqa: BLE001 - detail lookup is best effort
        return {}
    return {
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "description": info.get("description") or "",
        "track": info.get("track") or "",
        "artist": info.get("artist") or "",
        "album": info.get("album") or "",
        "channel_is_verified": info.get("channel_is_verified"),
    }


def _ranked_candidates(
    track: Track,
    limit: int,
    client: Optional[str],
    cookies=None,
    catalogue: Optional[TrackMetadata] = None,
    allow_user_uploads: bool = False,
) -> List[dict]:
    """Every acceptable candidate, best first.

    The download loop walks this list so a candidate with no audio-only stream
    can be skipped without failing the track.
    """
    candidates = search_candidates(track, limit=limit, client=client, cookies=cookies)
    if not candidates:
        return []

    scored = sorted(
        (
            (score_candidate(track, cand, catalogue, allow_user_uploads), cand)
            for cand in candidates
        ),
        key=lambda item: item[0],
        reverse=True,
    )

    # The flat music results have no uploader/duration; resolve only the best
    # few so a download does not pay for a metadata request per result.
    detailed = 0
    enriched = []
    for score, cand in scored:
        needs_details = cand.get("music") and (
            not cand.get("uploader") or cand.get("duration") is None
        )
        if needs_details and detailed < MUSIC_DETAIL_FETCH:
            extra = _candidate_details(cand, client, cookies)
            detailed += 1
            if extra:
                cand = {**cand, **extra}
                score = score_candidate(track, cand, catalogue, allow_user_uploads)
        enriched.append((score, cand))

    acceptable = [(score, cand) for score, cand in enriched if score >= MIN_SCORE]
    if not acceptable:
        return []

    def rank(item) -> tuple:
        score, cand = item
        kind = _candidate_source_kind(track, cand)
        # A fully resolved candidate (artist + duration known) is safer than a
        # flat YouTube-Music hit we could not inspect; then official beats
        # unofficial, and only then does the score matter.
        verified = int(
            cand.get("duration") is not None
            and bool(cand.get("artist") or cand.get("uploader"))
        )
        return (verified, _SOURCE_TIER.get(kind, 0), score)

    ranked = sorted(acceptable, key=rank, reverse=True)
    return [{**cand, "score": round(score, 3)} for score, cand in ranked]


def _best_candidate(
    track: Track,
    limit: int,
    client: Optional[str],
    cookies=None,
    catalogue: Optional[TrackMetadata] = None,
    allow_user_uploads: bool = False,
) -> Optional[dict]:
    ranked = _ranked_candidates(
        track, limit, client, cookies, catalogue, allow_user_uploads
    )
    return ranked[0] if ranked else None


def best_candidate(
    track: Track,
    limit: int = SEARCH_LIMIT,
    client: Optional[str] = None,
    cookies=None,
    catalogue: Optional[TrackMetadata] = None,
    allow_user_uploads: bool = False,
) -> Optional[dict]:
    """Pick the best-scoring candidate, or None when nothing clears MIN_SCORE.

    Pass ``catalogue`` (a Deezer :class:`~engine.enrich.TrackMetadata`) to
    enforce the catalogue duration and the explicit rating.  Without it, only
    the title/artist/source heuristics apply.
    """
    return _best_candidate(
        track, limit, client, cookies, catalogue, allow_user_uploads
    )


def _download_candidate(
    cand: dict,
    dest_dir: Path,
    timeout: int,
    client: Optional[str],
    cookies=None,
) -> Optional[Path]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        # Audio-only stream: never download video, so no video stream can leak
        # into the pipeline (and the file is smaller/faster on the stick too).
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "socket_timeout": timeout,
        "retries": 1,
        "noprogress": True,
    }
    opts.update(_base_opts(client, cookies))
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(cand["url"], download=True) or {}
    except Exception as exc:  # noqa: BLE001
        if is_no_audio_format_error(exc):
            raise NoAudioFormatError(
                f"no audio-only format for candidate {cand.get('id')}: {exc}"
            ) from exc
        raise DownloadError(f"download failed: {exc}") from exc

    path: Optional[str] = None
    for item in info.get("requested_downloads") or []:
        path = item.get("filepath") or item.get("_filename")
        if path:
            break
    if not path:
        path = info.get("_filename")
    if not path:
        return None

    result = Path(path)
    return result if result.is_file() else None


def _selected_source_quality(
    track: Track, cand: dict, catalogue: Optional[TrackMetadata] = None
) -> float:
    """Source-quality score of the chosen candidate (for the ResolvedFile)."""
    return source_quality(
        [str(cand.get("title") or ""), str(cand.get("description") or "")],
        uploader=str(cand.get("uploader") or cand.get("channel") or ""),
        description=str(cand.get("description") or ""),
        explicit=wanted_explicit(track, catalogue),
        track_title=track.title,
    )


def download_track_info(
    track: Track,
    dest_dir: str | Path,
    timeout: int = 600,
    rotator=None,
    cookies=None,
    catalogue: Optional[TrackMetadata] = None,
    allow_user_uploads: bool = False,
) -> Optional[dict]:
    """Download the best match and return ``{"path", "candidate", ...}``.

    ``download_track`` keeps returning just the path; this richer variant is
    what :class:`engine.resolver.Resolver` uses so the resolved record can carry
    the acquisition source (official audio vs video vs user upload).

    Returns None when nothing acceptable is found.  When a catalogue entry is
    supplied, the *actual* downloaded file is re-checked against the catalogue
    duration, so a video with a long intro can never slip through on metadata
    alone.  Raises DownloadError / AgeRestrictedError as before.

    Candidate with no audio-only stream (label upload / SABR) is a *candidate*
    failure: the next-ranked candidate is tried, and the track only fails when
    every acceptable candidate is exhausted.

    The "yt-dlp is not installed" error is raised by ``search_candidates``
    instead of being checked here, so tests that replace the search/download
    functions still exercise this function's own logic (and production still
    gets the same DownloadError before any download is attempted).
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    def _find(client, cookie_setting=None):
        return _ranked_candidates(
            track,
            limit=SEARCH_LIMIT,
            client=client,
            cookies=cookie_setting,
            catalogue=catalogue,
            allow_user_uploads=allow_user_uploads,
        )

    ranked = _with_client_fallback(
        lambda client: _find(client),
        rotator=rotator,
        cookies=cookies,
        cookie_fn=lambda client: _find(client, cookies),
    )
    if not ranked:
        return None

    def _fetch(cand, client, cookie_setting=None):
        return _download_candidate(
            cand, dest_dir, timeout, client, cookies=cookie_setting
        )

    path: Optional[Path] = None
    cand: Optional[dict] = None
    for option in ranked:
        try:
            path = _with_client_fallback(
                lambda client: _fetch(option, client),
                rotator=rotator,
                cookies=cookies,
                cookie_fn=lambda client: _fetch(option, client, cookies),
            )
        except NoAudioFormatError as exc:
            log.info(
                "skipping candidate %s for %s: no audio-only format (%s)",
                option.get("id"),
                track.label(),
                exc,
            )
            path = None
            continue
        if path is not None:
            cand = option
            break
    if path is None or cand is None:
        return None

    # Defence in depth: the candidate's advertised duration can lie (or be
    # missing).  Measure the file that actually landed in staging.
    if catalogue is not None and catalogue.duration:
        actual = media_duration(path)
        if actual is not None and not duration_matches(actual, catalogue.duration):
            log.warning(
                "rejecting downloaded file for %s: duration %.1fs != catalogue %.1fs",
                track.label(),
                actual,
                catalogue.duration,
            )
            try:
                path.unlink()
            except OSError:  # pragma: no cover - best effort cleanup
                pass
            return None

    return {
        "path": path,
        "candidate": cand,
        "confidence": 1.0,
        "source_quality": _selected_source_quality(track, cand, catalogue),
        "source_kind": _candidate_source_kind(track, cand),
    }


def download_track(
    track: Track,
    dest_dir: str | Path,
    timeout: int = 600,
    rotator=None,
    cookies=None,
    catalogue: Optional[TrackMetadata] = None,
) -> Optional[Path]:
    """Download the best match for `track`; return the audio file path.

    Returns None when no candidate scores high enough (the caller treats that as
    "not found"). Raises DownloadError when every client/rotation attempt fails,
    and AgeRestrictedError when YouTube demands a logged-in session.

    ``rotator`` is optional and only used when a block/bot-check error is seen:
    it must expose ``rotate() -> bool`` (see ``engine.vpn.VpnController``). It is
    never used for age gates.

    ``cookies`` enables the one age-gate retry; it is either a browser name
    (``"firefox"`` -> ``cookiesfrombrowser``) or a path to a cookie file
    (``cookiefile``).

    ``catalogue`` (a Deezer ``TrackMetadata``) makes the duration, artist and
    explicit rules enforceable; without it the historical heuristics apply.
    """
    info = download_track_info(
        track,
        dest_dir,
        timeout=timeout,
        rotator=rotator,
        cookies=cookies,
        catalogue=catalogue,
    )
    return info["path"] if info else None
