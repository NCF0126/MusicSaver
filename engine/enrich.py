"""Optional online metadata enrichment: explicit rating and genre.

The CSV exports this app consumes do not always say whether a track is explicit
and never say its genre.  That is the root of two reported problems:

* an explicit song downloaded from a music video could be the clean edit, and
  the saved file carried no advisory tag at all;
* "house" filler cannot be recognised from ``Artist - Title`` text alone.

Where available, this module looks the track up in Deezer's public catalogue
(no key, no login) and caches the answer on disk.  It is deliberately optional
and fail-soft: any network/API problem returns ``None``, the conversion carries
on, and the user's own CSV values always win.

Disable it with ``MUSICSAVER_METADATA=off`` (or ``none``/``0``).  The cache lives
in ``.state/metadata_cache.json`` (override the directory with
``MUSICSAVER_STATE_DIR``) and is re-used by later runs, so a playlist is
enriched once even when it is converted several times.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

from .text import clean_title, normalize, normalize_artist

log = logging.getLogger("musicsaver.enrich")

API_ROOT = "https://api.deezer.com"
DEFAULT_CACHE_NAME = "metadata_cache.json"
# Bumped to 3 when artist matching learned ampersand/stylised-punctuation
# equivalence: version-2 caches contain false "missing" entries for real records
# whose artist is spelled "Joan Jett and the Blackhearts" or "Ke$ha".  Older
# caches were written by different matching rules, so they are ignored and
# re-queried once instead of reusing those misses forever.
CACHE_VERSION = 3

# Deezer allows roughly 50 requests per 5 seconds; stay comfortably below it.
MIN_REQUEST_INTERVAL = 0.12
REQUEST_TIMEOUT = 8.0
SEARCH_LIMIT = 8
TITLE_THRESHOLD = 0.82

# How often the cache is written while a long job is running.
SAVE_EVERY = 10

# A candidate recording is the same song when its duration is this close to the
# catalogue's.  A 4% + 10 s window tolerates a radio edit's fade or a slightly
# longer album master, while a music-video upload (long intro, dialogue, sound
# effects, a full-album "song") falls well outside it.  Example: catalogue
# "Daft Punk - Alive" is 316 s; the 5174 s upload is not the same recording.
DURATION_ABS_TOLERANCE = 10.0
DURATION_REL_TOLERANCE = 0.04

# Words that name a *different recording* of a song.  They are ignored when
# the user's own title/album asks for that version.
_LIVE_TAKE_RE = re.compile(
    r"\b(?:live|unplugged|concert|in\s+concert|live\s+(?:at|from|in)\b)\b",
    re.IGNORECASE,
)
_REMIX_TAKE_RE = re.compile(
    r"\b(?:remix|re-mix|remixed|bootleg|mashup|mix)\b", re.IGNORECASE
)
_OTHER_TAKE_RE = re.compile(
    r"\b(?:instrumental|karaoke|cover|acoustic|demo|session|rehearsal"
    r"|outtake|alternate\s+take|boom\s+box|sped\s+up|slowed(?:\s+down)?"
    r"|nightcore)\b",
    re.IGNORECASE,
)
# Version labels that describe the *same* studio recording (or are orthogonal
# to the recording identity), so they do not make a candidate a different take.
_NEUTRAL_VERSION_RE = re.compile(
    r"\b(?:remaster(?:ed)?|album\s+version|original(?:\s+version)?|edition"
    r"|clean|explicit|uncensored|censored|radio\s+(?:edit|version)"
    r"|single\s+version|stereo|mono)\b",
    re.IGNORECASE,
)
_BRACKET_SEGMENT_RE = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")

# Qualifiers that describe the *credit/packaging* of the same recording, not a
# different version.  They are dropped from both sides of a title comparison:
# CSV exports carry "Song (feat. X)" / "Song (2015 Remastered Version)" while
# Deezer stores the same record as "Song".  Identifying version words (remix,
# live, acoustic, extended, dub, edit, instrumental, sped up, slowed, ...) are
# deliberately NOT listed here — see take_kind().
_CREDIT_SEGMENT_RE = re.compile(
    r"^\s*(?:feat\.?|ft\.?|featuring|with)\s+\S", re.IGNORECASE
)
_NON_IDENTIFYING_SEGMENT_RE = re.compile(
    r"^\s*(?:"
    r"(?:digitally\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
    r"|\d{4}\s+remaster(?:ed)?(?:\s+version)?"
    r"|deluxe(?:\s+(?:edition|version))?"
    r"|(?:album|single)\s+version"
    r"|explicit(?:\s+version)?|clean(?:\s+version)?"
    r")\s*$",
    re.IGNORECASE,
)
# The same qualifiers when YouTube/Deezer write them after a dash instead of in
# brackets ("Song - Remastered", "Song - 2011 Remaster").
_NON_IDENTIFYING_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:"
    r"(?:digitally\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
    r"|\d{4}\s+remaster(?:ed)?(?:\s+version)?"
    r"|deluxe(?:\s+(?:edition|version))?"
    r"|(?:album|single)\s+version"
    r"|explicit(?:\s+version)?|clean(?:\s+version)?"
    r")\s*$",
    re.IGNORECASE,
)

# A second-chance lookup when Deezer's track search buries the studio take
# under live/remix uploads (e.g. "Nirvana - Come As You Are"): inspect the CSV
# album's track list, then the artist's top tracks.
ALBUM_SEARCH_LIMIT = 6
ALBUM_TRACKLIST_FETCH = 2
ARTIST_TOP_LIMIT = 100

# Collaboration separators for artist strings ("A feat. B", "A & B", "A, B").
_FEATURE_SPLIT_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring|with)\s+", re.IGNORECASE
)
_COLLAB_SPLIT_RE = re.compile(
    r"\s*(?:,|&|/|\+|\band\b|\bwith\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b)\s*",
    re.IGNORECASE,
)
# Auto-generated YouTube channel naming ("Artist - Topic", "ArtistVEVO").
_CHANNEL_SUFFIXES = (" topic", " vevo", " official", " music", " records", " label")
_RUN_TOGETHER_SUFFIXES = ("vevo", "official", "tv", "music")


@dataclass
class TrackMetadata:
    """What an external catalogue says about one song."""

    explicit: Optional[bool] = None
    genres: List[str] = field(default_factory=list)
    album: str = ""
    artist: str = ""
    title: str = ""
    duration: Optional[float] = None
    source: str = "deezer"

    def as_dict(self) -> dict:
        return {
            "explicit": self.explicit,
            "genres": list(self.genres),
            "album": self.album,
            "artist": self.artist,
            "title": self.title,
            "duration": self.duration,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TrackMetadata":
        explicit = data.get("explicit")
        return cls(
            explicit=explicit if isinstance(explicit, bool) else None,
            genres=[str(g) for g in (data.get("genres") or [])],
            album=str(data.get("album") or ""),
            artist=str(data.get("artist") or ""),
            title=str(data.get("title") or ""),
            duration=float(data["duration"]) if data.get("duration") is not None else None,
            source=str(data.get("source") or "deezer"),
        )


def metadata_enabled() -> bool:
    """Whether online metadata enrichment is enabled (default: yes)."""
    value = os.environ.get("MUSICSAVER_METADATA", "deezer").strip().lower()
    return value not in {"", "0", "false", "no", "off", "none", "disabled"}


def default_cache_path() -> Path:
    override = os.environ.get("MUSICSAVER_STATE_DIR")
    base = Path(override) if override else Path(__file__).resolve().parent.parent / ".state"
    return base / DEFAULT_CACHE_NAME


def genre_blocked(genres: Iterable[str], blocked: Iterable[str]) -> bool:
    """True when any genre name contains one of the blocked words (case-insensitive)."""
    needles = [str(b).strip().lower() for b in (blocked or []) if str(b).strip()]
    if not needles:
        return False
    for genre in genres or ():
        haystack = str(genre).lower()
        if any(needle in haystack for needle in needles):
            return True
    return False


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def duration_matches(
    candidate_duration: Optional[float],
    catalogue_duration: Optional[float],
) -> bool:
    """True when *candidate_duration* is plausibly the catalogue recording.

    The tolerance is ``max(10 s, 4% of the catalogue duration)``.  An unknown
    duration on either side cannot prove a mismatch, so True is returned and the
    caller keeps its existing guard (45 s - 20 min) instead of inventing data.
    """
    if candidate_duration is None or catalogue_duration is None:
        return True
    try:
        candidate = float(candidate_duration)
        catalogue = float(catalogue_duration)
    except (TypeError, ValueError):
        return True
    if catalogue <= 0:
        return True
    tolerance = max(DURATION_ABS_TOLERANCE, DURATION_REL_TOLERANCE * catalogue)
    return abs(candidate - catalogue) <= tolerance


def primary_artist(artist: str) -> str:
    """The first credited artist: ``"A feat. B"`` -> ``"A"``.

    ``&``/``,`` collaborators are *not* dropped here (a duo is not a featured
    artist); :func:`artists_match` splits those only when comparing.
    """
    if not artist:
        return ""
    parts = _FEATURE_SPLIT_RE.split(str(artist), maxsplit=1)
    return parts[0].strip()


def _artist_variants(name: str) -> Set[str]:
    """Normalized spellings of one artist name (channel suffixes removed).

    Whole-name comparison treats commercial spellings of the same act as equal:
    ``Joan Jett & The Blackhearts`` / ``Joan Jett and the Blackhearts``,
    ``Ke$ha`` / ``Kesha``, ``AC/DC`` / ``ACDC``, ``T-Pain`` / ``TPain``,
    ``The Beatles`` / ``Beatles``.  A different act never passes because the
    variants are complete names (plus the usual channel/spaceless forms), not
    arbitrary substrings.
    """
    text = str(name or "").strip()
    if not text:
        return set()
    canonical = normalize_artist(text)
    if not canonical:
        return set()

    variants: Set[str] = set()
    # normalize() keeps punctuation as a space ("t pain"), normalize_artist()
    # removes it ("tpain"); both are real catalogue spellings.
    for base in {canonical, normalize(text)}:
        if not base:
            continue
        variants.add(base)
        # Channel handles run the artist name together ("SnoopDoggTV"), and
        # stylised names drop punctuation entirely ("AC/DC" -> "acdc").
        variants.add(base.replace(" ", ""))
        # "A & B"/"A and B" is also written without the conjunction ("A B").
        variants.add(base.replace(" and ", " "))

    expanded: Set[str] = set()
    for value in variants:
        expanded.add(value)
        if value.startswith("the "):
            expanded.add(value[4:])
        for suffix in _CHANNEL_SUFFIXES:
            if value.endswith(suffix):
                stripped = value[: -len(suffix)].strip()
                if stripped:
                    expanded.add(stripped)
                    if stripped.startswith("the "):
                        expanded.add(stripped[4:])
        for suffix in _RUN_TOGETHER_SUFFIXES:
            if value.endswith(suffix) and len(value) > len(suffix):
                expanded.add(value[: -len(suffix)].strip())
    return {v for v in expanded if v}


def artists_match(wanted: str, found: str) -> bool:
    """True when *found* credits the primary requested artist.

    Handles collaborations and YouTube channel naming, but never accepts a
    different act: ``"Nirvana"`` does not match ``"Kylesa - Topic"`` or
    ``"Nirvana Tribute Band"``.  A Topic channel alone is not proof.
    """
    wanted_variants = _artist_variants(primary_artist(wanted))
    if not wanted_variants or not found:
        return False
    credits = [str(found)]
    credits.extend(part for part in _COLLAB_SPLIT_RE.split(str(found)) if part.strip())
    for credit in credits:
        if wanted_variants & _artist_variants(credit):
            return True
    return False


def _artist_matches(wanted: str, found: str) -> bool:
    """Lenient artist match used for *catalogue search* results.

    Deezer's search is noisy; a result is still worth considering when one name
    contains the other.  Acquisition (engine.download) uses the stricter
    :func:`artists_match`.
    """
    if artists_match(wanted, found):
        return True
    a, b = normalize_artist(primary_artist(wanted)), normalize_artist(found)
    return bool(a and b) and (a in b or b in a)


# A live release can also be named without brackets ("Live at Reading",
# "MTV Unplugged", "BBC in Concert").  Only unambiguous release phrasing counts:
# "Dying to Live", "Long Live A$AP" and "Live Forever" are ordinary song/album
# titles, not live recordings.
_LIVE_RELEASE_RE = re.compile(
    r"\b(?:live\s+(?:at|from|in)\b|unplugged\b|in\s+concert\b)", re.IGNORECASE
)
_SEGMENT_LIVE_RE = re.compile(
    r"^\s*(?:live\b|unplugged\b|in\s+concert\b)", re.IGNORECASE
)


def _bracket_segments(text: str) -> List[str]:
    """Bracketed version suffixes of a title/album ("(Live)", "[Remix]")."""
    if not text:
        return []
    return [m.group(1) for m in _BRACKET_SEGMENT_RE.finditer(str(text))]


def _variant_kind(text: str) -> str:
    """Classify a title as a non-studio take ("live", "remix", "version").

    Only *version suffixes* count (bracketed, e.g. "Song (Live)"); a song that
    merely has "live" in its name ("Live Forever", "Dying to Live") is the
    studio recording.
    """
    for segment in _bracket_segments(text):
        if _LIVE_TAKE_RE.search(segment):
            return "live"
        if _REMIX_TAKE_RE.search(segment):
            return "remix"
        if _OTHER_TAKE_RE.search(segment):
            return "version"
    return ""


def _album_variant_kind(album: str) -> str:
    """Classify an album name as a live/remix release ("MTV Unplugged", ...)."""
    if not album:
        return ""
    for segment in _bracket_segments(album):
        if _SEGMENT_LIVE_RE.search(segment):
            return "live"
        if _REMIX_TAKE_RE.search(segment):
            return "remix"
    if _LIVE_RELEASE_RE.search(str(album)):
        return "live"
    return ""


def _wanted_variant(title: str, album: str) -> str:
    """The version the user explicitly asked for, or "" for the studio take."""
    return take_kind(title, album)


def _base_title(result: dict) -> str:
    """The catalogue's base title ("title_short") when Deezer provides it."""
    full = str(result.get("title") or "")
    return str(result.get("title_short") or "") or full


def _version_take_kind(version: str) -> str:
    """Classify a Deezer ``title_version`` ("(Live)", "(Remastered 2021)", ...).

    An unrecognised version label is treated as *not* the plain studio take: it
    is safer to look for the known studio recording and keep this result as the
    fallback when no plain take exists.
    """
    text = str(version or "").strip()
    if not text:
        return ""
    if _LIVE_TAKE_RE.search(text):
        return "live"
    if _REMIX_TAKE_RE.search(text):
        return "remix"
    if _NEUTRAL_VERSION_RE.search(text):
        return ""
    if _OTHER_TAKE_RE.search(text):
        return "version"
    return "version"


def take_kind(title: str, album: str = "", version: str = "") -> str:
    """Classify a recording as the studio take ("") or a named take.

    Returns ``"live"``/``"remix"``/``"version"`` for a different recording of
    the same song.  ``version`` is Deezer's ``title_version`` when available;
    otherwise the title's bracketed/trailing suffix and the album name are used.
    """
    version = str(version or "").strip()
    if version:
        return _version_take_kind(version)
    return _variant_kind(title) or _album_variant_kind(album)


def _result_take(result: dict) -> str:
    """The non-studio take a Deezer search result represents, or "" for studio."""
    album = result.get("album") or {}
    album_title = album.get("title") if isinstance(album, dict) else album
    return take_kind(
        str(result.get("title") or ""),
        str(album_title or ""),
        str(result.get("title_version") or ""),
    )


def _album_matches(wanted: str, found: str) -> bool:
    a, b = normalize(wanted), normalize(found)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _match_title(title: str) -> str:
    """Normalise a title for catalogue matching.

    Drops qualifiers that do not change which recording a title names —
    featured-artist credits, remaster labels and deluxe/single/album-version
    tags — so a CSV export's "All Eyez On Me (feat. Big Syke)" compares equal
    to Deezer's "All Eyez On Me".  Identifying versions (remix, live, acoustic,
    extended, dub, edit, instrumental, sped up/slowed, ...) are preserved so a
    remix row still looks for the remix record and a live take stays distinct.
    """
    if not title:
        return ""
    value = clean_title(str(title)) or str(title)

    def _replace(match: "re.Match[str]") -> str:
        segment = match.group(1)
        # A credit list or packaging label is never a version marker, even when
        # it happens to contain a take word (e.g. "(feat. Live)").
        if _CREDIT_SEGMENT_RE.match(segment) or _NON_IDENTIFYING_SEGMENT_RE.match(segment):
            return " "
        if (
            _LIVE_TAKE_RE.search(segment)
            or _REMIX_TAKE_RE.search(segment)
            or _OTHER_TAKE_RE.search(segment)
        ):
            return match.group(0)
        return match.group(0)

    value = _BRACKET_SEGMENT_RE.sub(_replace, value)
    # Unbracketed credit suffix ("Song feat. Artist") and the dash form of the
    # packaging qualifiers ("Song - 2011 Remaster").
    value = re.sub(
        r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$", "", value, flags=re.IGNORECASE
    )
    value = _NON_IDENTIFYING_SUFFIX_RE.sub("", value)
    value = re.sub(r"[\s\-–—!?.,;:]+$", "", value)
    return " ".join(value.split())


def _title_matches(wanted: str, found: str) -> bool:
    a = normalize(_match_title(wanted))
    b = normalize(_match_title(found))
    if not a or not b:
        return False
    return a == b or _ratio(a, b) >= TITLE_THRESHOLD


def _title_similarity(wanted: str, found: str) -> float:
    """Fuzzy title agreement with credit/packaging qualifiers removed."""
    return _ratio(normalize(_match_title(wanted)), normalize(_match_title(found)))


def _cache_key(artist: str, title: str) -> str:
    return f"{normalize(artist)}|{normalize(clean_title(title) or title)}"


class MetadataLookup:
    """Deezer lookups with an on-disk cache and a request throttle.

    ``fetch`` can be replaced in tests with a callable taking a URL and returning
    the decoded JSON object.  All network errors are swallowed: enrichment is a
    bonus, never a reason for a conversion to fail.
    """

    def __init__(
        self,
        cache_path: Optional[str | Path] = None,
        *,
        enabled: Optional[bool] = None,
        min_interval: float = MIN_REQUEST_INTERVAL,
        timeout: float = REQUEST_TIMEOUT,
        fetch: Optional[Callable[[str], dict]] = None,
    ) -> None:
        self.enabled = metadata_enabled() if enabled is None else bool(enabled)
        self.cache_path = Path(cache_path) if cache_path else default_cache_path()
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = float(timeout)
        self._fetch = fetch or self._fetch_json
        self._lock = threading.RLock()
        self._next_request = 0.0
        self._since_save = 0
        self._tracks: Dict[str, dict] = {}
        self._albums: Dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------------ cache
    def _load(self) -> None:
        if not self.cache_path.is_file():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a damaged cache is simply ignored
            return
        if not isinstance(data, dict):
            return
        # An older cache was written by different matching rules: its entries
        # (especially "missing" ones) can be wrong, so re-query once instead of
        # trusting them forever.  Negative caching still applies to the new
        # cache: a miss is only retried after the cache file is deleted.
        if data.get("version") != CACHE_VERSION:
            log.info(
                "ignoring metadata cache version %r (want %r)",
                data.get("version"),
                CACHE_VERSION,
            )
            return
        tracks = data.get("tracks")
        albums = data.get("albums")
        if isinstance(tracks, dict):
            self._tracks = {str(k): v for k, v in tracks.items() if isinstance(v, dict)}
        if isinstance(albums, dict):
            self._albums = {str(k): v for k, v in albums.items() if isinstance(v, dict)}

    def flush(self) -> None:
        """Write the cache atomically (safe to call from any thread)."""
        with self._lock:
            if not self.enabled:
                return
            payload = {
                "version": CACHE_VERSION,
                "updated_at": time.time(),
                "tracks": self._tracks,
                "albums": self._albums,
            }
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")
                with tmp.open("w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.cache_path)
                self._since_save = 0
            except OSError as exc:  # pragma: no cover - disk trouble
                log.warning("could not write metadata cache: %s", exc)

    # ------------------------------------------------------------------- http
    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self._next_request - now
        if wait > 0:
            time.sleep(wait)
        self._next_request = time.monotonic() + self.min_interval

    def _fetch_json(self, url: str) -> dict:  # pragma: no cover - network path
        request = urllib.request.Request(
            url, headers={"User-Agent": "MusicSaver/0.1 (metadata enrichment)"}
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _get_json(self, url: str) -> Optional[dict]:
        self._throttle()
        try:
            data = self._fetch(url)
        except Exception as exc:  # noqa: BLE001 - fail soft on any network error
            log.debug("metadata request failed: %s (%s)", url, exc)
            return None
        if not isinstance(data, dict) or data.get("error"):
            return None
        return data

    # --------------------------------------------------------------- lookups
    def _album_genres(self, album_id) -> tuple[List[str], Optional[bool]]:
        if album_id is None:
            return [], None
        key = str(album_id)
        cached = self._albums.get(key)
        if cached is not None:
            return [str(g) for g in cached.get("genres") or []], (
                cached.get("explicit") if isinstance(cached.get("explicit"), bool) else None
            )
        data = self._get_json(f"{API_ROOT}/album/{urllib.parse.quote(key)}")
        if not data:
            return [], None
        genres = [
            str(item.get("name"))
            for item in ((data.get("genres") or {}).get("data") or [])
            if item.get("name")
        ]
        explicit = data.get("explicit_lyrics")
        explicit = explicit if isinstance(explicit, bool) else None
        with self._lock:
            self._albums[key] = {"genres": genres, "explicit": explicit}
            self._bump_save()
        return genres, explicit

    def _pick(self, artist: str, title: str, album: str, results: List[dict]) -> Optional[dict]:
        matched = []
        for result in results:
            result_artist = str((result.get("artist") or {}).get("name") or "")
            # Deezer's title_short is the base title without any version suffix,
            # which keeps "(Live)"/"(Remastered 2021)" results comparable to the
            # CSV row instead of being sorted out by a low fuzzy ratio. The full
            # title still matters when the row asks for a named take
            # ("Around the World (I:Cube Remix)").
            full_title = str(result.get("title") or "")
            if _artist_matches(artist, result_artist) and (
                _title_matches(title, full_title)
                or _title_matches(title, _base_title(result))
            ):
                matched.append(result)
        if not matched:
            return None

        wanted_album = normalize(album)
        wanted_take = _wanted_variant(title, album)

        def rank(result: dict) -> tuple:
            result_title = _base_title(result)
            result_album = str((result.get("album") or {}).get("title") or "")
            album_norm = normalize(result_album)
            album_match = bool(wanted_album) and (
                album_norm == wanted_album
                or wanted_album in album_norm
                or album_norm in wanted_album
            )
            # Prefer the recording the user asked for: the studio take by
            # default, or the named take (Live/Remix) when the title asks for
            # it. A live take must never outrank the studio recording just
            # because it carries an explicit flag.
            result_take = _result_take(result)
            take_ok = (result_take == wanted_take) if wanted_take else not result_take
            # When the same song exists as both clean and explicit, the user
            # wants the explicit one; genuine clean-only songs stay clean.
            is_explicit = bool(result.get("explicit_lyrics"))
            title_ratio = _title_similarity(title, result_title)
            return (take_ok, album_match, title_ratio, is_explicit)

        return max(matched, key=rank)

    # ------------------------------------------------- studio-take fallback
    def _studio_results(
        self, artist: str, title: str, results: List[dict]
    ) -> List[dict]:
        """The plain studio recording among *results* (empty when none)."""
        studios = []
        for result in results:
            result_artist = str((result.get("artist") or {}).get("name") or "")
            if not _artist_matches(artist, result_artist):
                continue
            if not (
                _title_matches(title, str(result.get("title") or ""))
                or _title_matches(title, _base_title(result))
            ):
                continue
            if _result_take(result):
                continue
            studios.append(result)
        return studios

    def _rank_studio(self, title: str, album: str, studios: List[dict]) -> dict:
        wanted_album = normalize(album)

        def rank(result: dict) -> tuple:
            base = _base_title(result)
            # Prefer an untagged studio title ("Come As You Are") over a
            # remaster/edition label of the same recording.
            plain = 0 if str(result.get("title_version") or "").strip() else 1
            result_album = normalize(str((result.get("album") or {}).get("title") or ""))
            album_match = bool(wanted_album) and (
                result_album == wanted_album
                or wanted_album in result_album
                or result_album in wanted_album
            )
            return (
                plain,
                album_match,
                _title_similarity(title, base),
                bool(result.get("explicit_lyrics")),
            )

        return max(studios, key=rank)

    def _find_studio_recording(
        self,
        artist: str,
        title: str,
        album: str,
        picked: Optional[dict],
    ) -> Optional[dict]:
        """Find the plain studio recording when the search buried it.

        Deezer's relevance ranking puts "(Live)" uploads above the album
        recording for some songs ("Nirvana - Come As You Are").  The album the
        CSV names is authoritative, so look at its track list first; otherwise
        (or additionally) scan the artist's top tracks.  Only ever *upgrades*:
        the catalogued live/rehearsal result stays the fallback when no studio
        take exists.
        """
        if album and normalize(album):
            query = f"{artist} {album}"
            data = self._get_json(
                f"{API_ROOT}/search/album?q={urllib.parse.quote(query)}"
                f"&limit={ALBUM_SEARCH_LIMIT}"
            )
            fetched = 0
            for album_result in (data or {}).get("data") or []:
                if fetched >= ALBUM_TRACKLIST_FETCH:
                    break
                album_artist = str((album_result.get("artist") or {}).get("name") or "")
                album_title = str(album_result.get("title") or "")
                if not _artist_matches(artist, album_artist):
                    continue
                if not _album_matches(album, album_title):
                    continue
                fetched += 1
                album_id = album_result.get("id")
                if album_id is None:
                    continue
                tracks = self._get_json(
                    f"{API_ROOT}/album/{urllib.parse.quote(str(album_id))}/tracks?limit=100"
                )
                studios = self._studio_results(
                    artist, title, list((tracks or {}).get("data") or [])
                )
                if studios:
                    studio = dict(self._rank_studio(title, album, studios))
                    # Album track lists omit the album object; restore it so
                    # the metadata carries the real release title/genres.
                    if not (studio.get("album") or {}).get("id"):
                        studio["album"] = {
                            "id": album_id,
                            "title": album_title,
                        }
                    return studio

        picked_artist = (picked or {}).get("artist") or {}
        artist_id = picked_artist.get("id") if isinstance(picked_artist, dict) else None
        if artist_id is None:
            found = self._get_json(
                f"{API_ROOT}/search/artist?q={urllib.parse.quote(artist)}&limit=1"
            )
            rows = list((found or {}).get("data") or [])
            if rows and _artist_matches(artist, str((rows[0].get("name") or ""))):
                artist_id = rows[0].get("id")
        if artist_id is not None:
            top = self._get_json(
                f"{API_ROOT}/artist/{urllib.parse.quote(str(artist_id))}"
                f"/top?limit={ARTIST_TOP_LIMIT}"
            )
            studios = self._studio_results(
                artist, title, list((top or {}).get("data") or [])
            )
            if studios:
                return self._rank_studio(title, album, studios)
        return None

    def lookup(
        self, artist: str, title: str, album: str = ""
    ) -> Optional[TrackMetadata]:
        """Look up one song; returns None when disabled, offline or unmatched."""
        if not self.enabled or not artist or not title:
            return None
        key = _cache_key(artist, title)
        with self._lock:
            cached = self._tracks.get(key)
            if cached is not None:
                return None if cached.get("missing") else TrackMetadata.from_dict(cached)

        query = f"{artist} {_match_title(title) or title}"
        url = f"{API_ROOT}/search?q={urllib.parse.quote(query)}&limit={SEARCH_LIMIT}"
        data = self._get_json(url)
        if not data:
            return None
        results = list(data.get("data") or [])
        result = self._pick(artist, title, album, results)
        wanted_take = _wanted_variant(title, album)
        # Deezer's search buries the studio recording under live uploads for
        # some songs; find the record the user actually wants before giving up.
        if wanted_take == "" and (result is None or _result_take(result)):
            studio = self._find_studio_recording(artist, title, album, result)
            if studio is not None:
                result = studio
        if result is None:
            # Cache a negative result so an unmatched song is not re-queried on
            # every run; a later retry can be forced by deleting the cache file.
            with self._lock:
                self._tracks[key] = {"source": "deezer", "missing": True}
                self._bump_save()
            return None

        album_obj = result.get("album") or {}
        genres, album_explicit = self._album_genres(album_obj.get("id"))
        explicit = result.get("explicit_lyrics")
        if not isinstance(explicit, bool):
            explicit = album_explicit
        # Use the plain base title for neutral edition labels ("(Remastered
        # 2021)", "(Album Version)"), but keep genuinely different takes
        # ("(Live)", "(I:Cube Remix)") in the title: that is the recording.
        result_title = str(result.get("title") or "")
        result_version = str(result.get("title_version") or "").strip()
        if result_version and _version_take_kind(result_version) == "":
            catalogued_title = _base_title(result) or result_title
        else:
            catalogued_title = result_title
        metadata = TrackMetadata(
            explicit=explicit,
            genres=genres,
            album=str(album_obj.get("title") or ""),
            artist=str((result.get("artist") or {}).get("name") or ""),
            # Prefer the plain base title: the *recording* is "Come As You
            # Are", not "Come As You Are (Remastered 2021)".
            title=catalogued_title,
            duration=float(result["duration"]) if result.get("duration") else None,
            source="deezer",
        )
        with self._lock:
            self._tracks[key] = metadata.as_dict()
            self._bump_save()
        return metadata

    def lookup_track(self, track) -> Optional[TrackMetadata]:
        """Convenience wrapper for a :class:`engine.models.Track`."""
        return self.lookup(track.artist, track.title, track.album)

    # ------------------------------------------------------------------ misc
    def _bump_save(self) -> None:
        self._since_save += 1
        if self._since_save >= SAVE_EVERY:
            self.flush()

    def __del__(self):  # pragma: no cover - best-effort flush
        try:
            self.flush()
        except Exception:
            pass
