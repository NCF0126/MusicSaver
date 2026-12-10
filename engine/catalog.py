"""Catalogue search and preview metadata for the Search tab.

The Search tab needs one provider-neutral row shape: the browser must never
have to know whether a result came from iTunes or Deezer.  iTunes is the
primary source (its 30 s previews are reliable); Deezer is the fallback used
when iTunes returns nothing or errors.

Only the Python standard library is used for HTTP (``urllib.request``), so the
app gains no new dependency.  Search responses are cached in memory for a few
minutes, with a hard entry cap, because a search box can be pressed repeatedly
while the user types.

Security note: :func:`preview_allowed` is an SSRF guard.  The preview endpoint
proxies a remote URL supplied by the browser, so it must only ever reach the
catalogue/CDN hosts this module itself produces.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from .text import normalize

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
DEEZER_SEARCH_URL = "https://api.deezer.com/search"

# A search must never make the UI hang; six seconds is enough for both APIs.
REQUEST_TIMEOUT = 6.0
CACHE_TTL = 300.0  # 5 minutes
CACHE_MAX = 256

USER_AGENT = "MusicSaver/0.1 (catalogue search)"

# Hosts the preview proxy may fetch from.  A host is allowed when it is one of
# these names or a subdomain of one of them (the dot boundary is important:
# ``evil.itunes.apple.com.attacker.tld`` must not match ``itunes.apple.com``).
PREVIEW_HOSTS = (
    "itunes.apple.com",
    "mzstatic.com",
    "deezer.com",
    "dzcdn.net",
)

# The normalised row shape shared by every provider.
ROW_FIELDS = (
    "id",
    "title",
    "artist",
    "album",
    "track_number",
    "disc_number",
    "year",
    "duration_s",
    "genre",
    "explicit",
    "artwork_url",
    "preview_url",
    "isrc",
    "source",
)


class _CacheEntry:
    __slots__ = ("expires", "results", "sources")

    def __init__(self, expires: float, results: List[dict], sources: dict) -> None:
        self.expires = expires
        self.results = results
        self.sources = sources


_CACHE: Dict[str, _CacheEntry] = {}
_CACHE_LOCK = threading.RLock()


def clear_cache() -> None:
    """Drop every cached search (used by tests and manual troubleshooting)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _text(value: object) -> str:
    return str(value or "").strip()


def _int_or_none(value: object) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _year_from_date(value: object) -> Optional[int]:
    text = _text(value)
    if len(text) >= 4 and text[:4].isdigit():
        return int(text[:4])
    return None


def _duration_s(value: object) -> Optional[int]:
    """Seconds from an API duration (Deezer) or milliseconds (iTunes)."""
    number = _int_or_none(value)
    if number is None:
        return None
    return int(round(number))


def _row(
    *,
    row_id: str,
    title: str,
    artist: str,
    album: str = "",
    track_number: Optional[int] = None,
    disc_number: Optional[int] = None,
    year: Optional[int] = None,
    duration_s: Optional[int] = None,
    genre: str = "",
    explicit: Optional[bool] = None,
    artwork_url: str = "",
    preview_url: str = "",
    isrc: str = "",
    source: str,
) -> dict:
    return {
        "id": row_id,
        "title": title,
        "artist": artist,
        "album": album,
        "track_number": track_number,
        "disc_number": disc_number,
        "year": year,
        "duration_s": duration_s,
        "genre": genre,
        "explicit": explicit,
        "artwork_url": artwork_url,
        "preview_url": preview_url,
        "isrc": isrc,
        "source": source,
    }


def upsize_artwork(url: str) -> str:
    """Ask iTunes for the 600 px artwork instead of its 100 px thumbnail."""
    text = _text(url)
    if not text:
        return ""
    # iTunes artwork URLs carry the requested size in the path, e.g.
    # ``.../Music221/v4/.../100x100bb.jpg``.  Bumping it is a plain replace.
    return text.replace("100x100bb", "600x600bb")


def _itunes_explicit(item: dict) -> Optional[bool]:
    """Map iTunes' explicitness spellings to True / False / None."""
    for key in ("trackExplicitness", "collectionExplicitness"):
        value = _text(item.get(key)).lower()
        if value == "explicit":
            return True
        if value in ("cleaned", "notexplicit", "not explicit"):
            return False
    return None


def normalize_itunes(payload: dict) -> List[dict]:
    """Turn an iTunes Search API payload into the shared row shape."""
    rows: List[dict] = []
    for item in (payload or {}).get("results") or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("trackName"))
        artist = _text(item.get("artistName"))
        if not title or not artist:
            continue
        track_id = item.get("trackId")
        if track_id in (None, ""):
            row_id = f"itunes:{normalize(artist)}|{normalize(title)}"
        else:
            row_id = f"itunes:{track_id}"
        # iTunes reports trackTimeMillis, not seconds.
        millis = _duration_s(item.get("trackTimeMillis"))
        rows.append(
            _row(
                row_id=row_id,
                title=title,
                artist=artist,
                album=_text(item.get("collectionName")),
                track_number=_int_or_none(item.get("trackNumber")),
                disc_number=_int_or_none(item.get("discNumber")),
                year=_year_from_date(item.get("releaseDate")),
                duration_s=millis // 1000 if millis is not None else None,
                genre=_text(item.get("primaryGenreName")),
                explicit=_itunes_explicit(item),
                artwork_url=upsize_artwork(
                    _text(item.get("artworkUrl100") or item.get("artworkUrl600"))
                ),
                preview_url=_text(item.get("previewUrl")),
                isrc=_text(item.get("isrc")),
                source="itunes",
            )
        )
    return rows


def normalize_deezer(payload: dict) -> List[dict]:
    """Turn a Deezer search payload into the shared row shape."""
    rows: List[dict] = []
    for item in (payload or {}).get("data") or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title") or item.get("title_short"))
        artist_obj = item.get("artist") if isinstance(item.get("artist"), dict) else {}
        artist = _text(artist_obj.get("name"))
        if not title or not artist:
            continue
        album_obj = item.get("album") if isinstance(item.get("album"), dict) else {}
        track_id = item.get("id")
        if track_id in (None, ""):
            row_id = f"deezer:{normalize(artist)}|{normalize(title)}"
        else:
            row_id = f"deezer:{track_id}"
        explicit = item.get("explicit_lyrics")
        if not isinstance(explicit, bool):
            explicit = None
        rows.append(
            _row(
                row_id=row_id,
                title=title,
                artist=artist,
                album=_text(album_obj.get("title")),
                track_number=_int_or_none(
                    album_obj.get("track_position", item.get("track_position"))
                ),
                disc_number=_int_or_none(
                    album_obj.get("disk_number", item.get("disk_number"))
                ),
                year=_year_from_date(album_obj.get("release_date")),
                duration_s=_duration_s(item.get("duration")),
                genre=_text(item.get("genre")),
                explicit=explicit,
                artwork_url=_text(
                    album_obj.get("cover_xl")
                    or album_obj.get("cover_big")
                    or album_obj.get("cover_medium")
                    or album_obj.get("cover")
                ),
                preview_url=_text(item.get("preview")),
                isrc=_text(item.get("isrc")),
                source="deezer",
            )
        )
    return rows


def _fetch_json(url: str) -> dict:
    """Fetch one JSON object (stdlib only; tests replace this function)."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        raw = response.read()
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else {}


def _search_itunes(query: str, limit: int) -> List[dict]:
    url = (
        f"{ITUNES_SEARCH_URL}?term={urllib.parse.quote_plus(query)}"
        f"&entity=song&limit={int(limit)}&country=US"
    )
    return normalize_itunes(_fetch_json(url))


def _search_deezer(query: str, limit: int) -> List[dict]:
    url = (
        f"{DEEZER_SEARCH_URL}?q={urllib.parse.quote_plus(query)}"
        f"&limit={int(limit)}"
    )
    return normalize_deezer(_fetch_json(url))


def _cache_key(query: str, limit: int) -> str:
    return f"{normalize(query)}|{int(limit)}"


def _prune(now: float) -> None:
    """Keep the cache inside its TTL and size bound (caller holds the lock)."""
    expired = [key for key, entry in _CACHE.items() if entry.expires <= now]
    for key in expired:
        _CACHE.pop(key, None)
    while len(_CACHE) > CACHE_MAX:
        # dict preserves insertion order: drop the oldest entry first.
        _CACHE.pop(next(iter(_CACHE)))


def _remember(key: str, results: List[dict], sources: dict) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        _CACHE[key] = _CacheEntry(
            expires=now + CACHE_TTL,
            results=[dict(row) for row in results],
            sources=dict(sources),
        )
        _prune(now)


def search(query: str, limit: int = 20) -> dict:
    """Search the catalogue and return provider-neutral rows.

    Returns ``{"results": [...], "sources": {...}, "cached": bool}``.  iTunes is
    tried first; Deezer is consulted only when iTunes yields zero usable rows or
    raises.  ``sources`` reports the row count each provider produced (and the
    provider error when there was one).  A blank query returns an empty result
    without touching the network.
    """
    text = _text(query)
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = 20
    wanted = max(1, min(wanted, 50))
    if not text:
        return {"results": [], "sources": {}, "cached": False}

    key = _cache_key(text, wanted)
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is not None:
            if entry.expires > now:
                return {
                    "results": [dict(row) for row in entry.results],
                    "sources": dict(entry.sources),
                    "cached": True,
                }
            _CACHE.pop(key, None)

    sources: Dict[str, object] = {}
    results: List[dict] = []

    itunes_rows: List[dict] = []
    try:
        itunes_rows = _search_itunes(text, wanted)
    except Exception as exc:  # noqa: BLE001 - fall back to Deezer
        sources["itunes_error"] = type(exc).__name__
    sources["itunes"] = len(itunes_rows)

    if itunes_rows:
        results = itunes_rows
    else:
        deezer_rows: List[dict] = []
        try:
            deezer_rows = _search_deezer(text, wanted)
        except Exception as exc:  # noqa: BLE001 - report, do not fail the search
            sources["deezer_error"] = type(exc).__name__
        sources["deezer"] = len(deezer_rows)
        results = deezer_rows

    _remember(key, results, sources)
    return {"results": results, "sources": sources, "cached": False}


def preview_allowed(url: str) -> bool:
    """True only for https preview URLs on the catalogue/CDN hosts.

    This is the SSRF guard for ``GET /api/preview``.  It rejects:

    * any non-https scheme;
    * userinfo in the authority (``https://itunes.apple.com@evil.tld/``);
    * hosts that merely *contain* a trusted name
      (``evil.itunes.apple.com.attacker.tld``);
    * look-alike hosts that are not subdomains, using a dot boundary.
    """
    text = _text(url)
    if not text:
        return False
    # Backslashes and whitespace have confused URL parsers before; the preview
    # endpoint never needs them.
    if any(ch.isspace() for ch in text) or "\\" in text:
        return False
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    # Reject any userinfo rather than relying on the parser to strip it.
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    for allowed in PREVIEW_HOSTS:
        if host == allowed or host.endswith("." + allowed):
            return True
    return False
