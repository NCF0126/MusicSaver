"""Text normalization, title cleaning, and filename sanitization helpers."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, List, Optional, Tuple

# Junk suffixes that YouTube/Spotify rips commonly append to titles.
_JUNK_PATTERNS = [
    r"[\(\[]\s*(?:official\s*(?:music\s*)?video|official\s*audio|official\s*lyric\s*video|lyric\s*video|lyrics?|audio|hd|hq|visuali[sz]er|explicit|clean|remaster(?:ed)?|m/?v)\s*[\)\]]",
    r"\s*-\s*(?:official\s*(?:music\s*)?video|official\s*audio|lyric\s*video)\s*$",
]

_ILLEGAL_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")
_CURLY = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"})


def ascii_fold(text: str) -> str:
    """Transliterate to ASCII where possible (Phonk ツ -> Phonk)."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKD", text)
    return folded.encode("ascii", "ignore").decode("ascii")


def collapse_ws(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def drop_empty_brackets(text: str) -> str:
    """Remove ``()``/``[]`` left when transliteration drops the inner script.

    "Gangnam Style (강남스타일)" folds to "Gangnam Style ()" because the Korean
    has no ASCII equivalent; the empty pair is noise in a filename.
    """
    out = re.sub(r"\(\s*\)", "", text)
    out = re.sub(r"\[\s*\]", "", out)
    return collapse_ws(out)


def clean_title(title: str) -> str:
    """Strip '(Official Video)', '[HD]', etc. from a title and straighten quotes."""
    if not title:
        return ""
    out = title.translate(_CURLY)
    for pattern in _JUNK_PATTERNS:
        out = re.sub(pattern, "", out, flags=re.IGNORECASE)
    out = collapse_ws(out)
    # Drop a dangling separator left behind by a stripped suffix.
    out = re.sub(r"[\s\-–—]+$", "", out).strip()
    return out


# Markers used to infer explicitness from a title/album *before* clean_title
# strips them. Only bracketed markers count on purpose, so a song genuinely
# named "Clean" or "Explicit" is not mislabelled.
_BRACKET_MARKER = re.compile(r"[\(\[]\s*([^\)\]]{1,48}?)\s*[\)\]]")
_CLEAN_MARKER_RE = re.compile(
    r"\b(?:clean(?:\s+version)?|radio\s+(?:edit|version)|edited(?:\s+version)?"
    r"|censored|family\s+friendly|kidz\s+bop)\b",
    re.IGNORECASE,
)
_EXPLICIT_MARKER_RE = re.compile(
    r"\b(?:explicit|uncensored|dirty\s+version|unrated)\b", re.IGNORECASE
)


def explicit_from_text(*parts: str) -> Optional[bool]:
    """Infer the advisory rating from bracketed markers like ``(Explicit)``.

    Returns ``True`` for an explicit marker, ``False`` for a clean/edited marker
    and ``None`` when the text says nothing either way. When both kinds appear,
    the text is ambiguous and ``None`` is returned.
    """
    clean = explicit = False
    for part in parts:
        if not part:
            continue
        for match in _BRACKET_MARKER.finditer(str(part)):
            marker = match.group(1)
            if _EXPLICIT_MARKER_RE.search(marker):
                explicit = True
            if _CLEAN_MARKER_RE.search(marker):
                clean = True
    if explicit and not clean:
        return True
    if clean and not explicit:
        return False
    return None


def strip_artist_prefix(artist: str, title: str) -> str:
    """Drop a leading ``Artist - `` from a title that repeats the artist.

    Downloads and hand-made libraries often store a full
    ``Artist - Song (Official Video)`` string in the *title* tag; without this
    the same recording gets two different song identities (which is how the
    library grew ``Song (2)`` copies).
    """
    if not artist or not title:
        return title
    match = re.match(r"^\s*(.+?)\s+-\s+(.+)$", title)
    if not match:
        return title
    lead, rest = match.group(1).strip(), match.group(2).strip()
    if not rest:
        return title
    wanted, found = normalize(artist), normalize(lead)
    if wanted and (found == wanted or found.startswith(wanted + " ") or wanted.startswith(found + " ")):
        return rest
    return title


_SYMBOLS = re.compile(r"[^\w\s]")
# Stylised artist spellings substitute letters with currency glyphs: "Ke$ha",
# "A$AP Rocky", "Ty Dolla $ign".  Map them back before punctuation handling;
# other symbols are space-separated (normalize) or removed (compact forms).
_STYLISED_SYMBOLS = str.maketrans({"$": "s", "\u20ac": "e", "\u00a3": "l", "\u00a5": "y"})


def normalize(text: str) -> str:
    """Lowercase, ASCII-fold, strip punctuation, collapse spaces — for matching."""
    if not text:
        return ""
    out = ascii_fold(str(text).translate(_STYLISED_SYMBOLS)).lower()
    out = re.sub(r"[^\w\s]", " ", out)
    return collapse_ws(out)


def normalize_compact(text: str) -> str:
    """Like :func:`normalize` but removes punctuation without adding spaces.

    Catalogue artists are spelled both ways: ``Ke$ha``/``Kesha``,
    ``AC/DC``/``ACDC``, ``T-Pain``/``TPain``.  Matching punctuation as a space
    ("ke ha") and punctuation as nothing ("kesha") are both useful variants;
    this returns the compact one.
    """
    if not text:
        return ""
    out = _SYMBOLS.sub(
        "", ascii_fold(str(text).translate(_STYLISED_SYMBOLS)).lower()
    )
    return collapse_ws(out)


def normalize_artist(text: str) -> str:
    """Canonical artist identity for *comparison* (never for tags/filenames).

    Expands ``&`` to ``and`` and removes punctuation without inserting a space,
    so commercial spellings of the same act compare equal:

    * ``Joan Jett & The Blackhearts`` == ``Joan Jett and the Blackhearts``
    * ``Ke$ha`` == ``Kesha``; ``AC/DC`` == ``ACDC``; ``T-Pain`` == ``TPain``

    Callers compare whole names (plus explicit variants), so a different act is
    not confused with the wanted one.
    """
    if not text:
        return ""
    out = ascii_fold(str(text).translate(_STYLISED_SYMBOLS)).lower()
    out = re.sub(r"\s*&\s*", " and ", out)
    out = _SYMBOLS.sub("", out)
    return collapse_ws(out)


def split_features(artist: str, title: str) -> Tuple[str, List[str]]:
    """Return (primary_artist, [featured_artists]) from artist/title text."""
    features: List[str] = []

    for match in re.finditer(
        r"[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^\)\]]+)[\)\]]",
        f"{title}",
        flags=re.IGNORECASE,
    ):
        for part in re.split(r"\s*(?:,|&|/|\band\b)\s*", match.group(1)):
            if part.strip():
                features.append(part.strip())

    # "A feat. B" in the artist field: keep A primary, B featured.
    primary = artist
    m = re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", artist, maxsplit=1, flags=re.IGNORECASE)
    if len(m) == 2:
        primary = m[0].strip()
        for part in re.split(r"\s*(?:,|&|/|\band\b)\s*", m[1]):
            if part.strip():
                features.append(part.strip())

    # De-duplicate while preserving order.
    seen = set()
    uniq = []
    for f in features:
        key = normalize(f)
        if key and key not in seen:
            seen.add(key)
            uniq.append(f)
    return (primary.strip(), uniq)


def dedupe_key(artist: str, title: str) -> str:
    return f"{normalize(artist)}|{normalize(title)}"


def sanitize_filename(name: str, max_len: int = 60, replacement: str = " ") -> str:
    """Make a head-unit-safe filename stem (no extension)."""
    if not name:
        return "Unknown"
    out = name.translate(_CURLY)
    out = _ILLEGAL_FILENAME.sub(replacement, out)
    out = ascii_fold(out)
    out = drop_empty_brackets(collapse_ws(out)).strip(" .")
    if not out:
        out = "Unknown"
    if len(out) > max_len:
        out = out[:max_len].rstrip(" .")
    return out


def safe_component(name: str, max_len: int = 48) -> str:
    """Sanitize a folder component (artist/album)."""
    return sanitize_filename(name, max_len=max_len)


def smart_component(name: str, max_len: int = 60) -> str:
    """Sanitize a path component without cutting words in half.

    :func:`sanitize_filename` is a hard character cut: a 75-character catalogue
    title became ``Downtown (feat. Melle Mel, Grandmaster Caz, Kool`` with an
    unbalanced bracket.  This variant cuts at the last whole word and then drops
    a dangling ``(...``/``[...`` fragment left by the cut, so a reused name is
    always readable.  Names that already fit are returned unchanged.
    """
    if not name:
        return "Unknown"
    out = name.translate(_CURLY)
    out = _ILLEGAL_FILENAME.sub(" ", out)
    out = ascii_fold(out)
    out = drop_empty_brackets(collapse_ws(out)).strip(" .")
    if not out:
        return "Unknown"
    if len(out) <= max_len:
        return out
    window = out[: max_len + 1]
    space = window.rfind(" ")
    out = out[:space] if space >= max_len // 2 else out[:max_len]
    out = out.rstrip(" -&,;:/")
    for _ in range(4):
        opens = out.count("(") - out.count(")")
        brackets = out.count("[") - out.count("]")
        if opens <= 0 and brackets <= 0:
            break
        opener, closer = (("(", ")")) if opens > 0 else (("[", "]"))
        idx = out.rfind(opener)
        if idx <= 0:
            break
        segment = out[idx:]
        # A qualifier such as "(Live at ...)" or "(Original Instrumental Mix)"
        # changes what the file is; close it instead of dropping the fact that
        # the recording is live or a remix.  A short dangling fragment
        # ("(Original", "(Remi") is noise and is removed instead.
        if len(segment) >= 12 and len(out) + 1 <= max_len:
            out = f"{out}{closer}"
        else:
            out = out[:idx].rstrip(" -&,;:/")
    return out or "Unknown"
