"""Metadata tagging (ID3v2.3 + ID3v1.1 for MP3) tuned for car head units."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .text import clean_title

_MAX_ART_BYTES = 500 * 1024  # head units dislike enormous embedded art


def read_tags(path: str | Path) -> dict:
    """Best-effort normalized tag read (title/artist/album/track/year)."""
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path), easy=True)
        if audio is None:
            return {}
        out = {}
        for key in ("title", "artist", "album", "tracknumber", "date", "genre"):
            values = audio.get(key)
            if values:
                out[key] = str(values[0])
        return out
    except Exception:
        return {}


def _advisory_to_bool(value) -> Optional[bool]:
    """Interpret the usual advisory-tag encodings (ID3 1/2, MP4 1/2/4, words)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    text_values = getattr(value, "text", None)
    if text_values:
        value = text_values[0]
    text = str(value).strip().lower()
    if text in {"1", "true", "explicit", "yes", "e"}:
        return True
    if text in {"2", "4", "false", "clean", "no"}:
        return False
    return None


def read_explicit(path: str | Path) -> Optional[bool]:
    """Read the advisory/explicit rating from a file, if it carries one."""
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path))
        tags = getattr(audio, "tags", None) if audio is not None else None
        if not tags:
            return None
        keys = []
        try:
            keys = list(tags.keys())
        except Exception:  # noqa: BLE001 - some tag containers are odd
            keys = []
        for key in keys:
            upper = str(key).upper()
            if upper in {"TXXX:ITUNESADVISORY", "ITUNESADVISORY"}:
                rating = _advisory_to_bool(tags[key])
                if rating is not None:
                    return rating
        for key in ("rtng", "WM/ParentalRating", "ITUNESADVISORY", "explicit"):
            try:
                value = tags.get(key)
            except Exception:  # noqa: BLE001
                value = None
            rating = _advisory_to_bool(value)
            if rating is not None:
                return rating
        return None
    except Exception:  # noqa: BLE001 - a broken header must not break anything
        return None


def _write_advisory_id3(tags, explicit: Optional[bool]) -> None:
    from mutagen.id3 import TXXX

    # Always clear the old frame first: re-tagging a file must not leave a stale
    # "explicit" advisory behind when the catalogue says clean or unrated.
    tags.delall("TXXX:ITUNESADVISORY")
    if explicit is None:
        return
    tags.add(
        TXXX(
            encoding=1,
            desc="ITUNESADVISORY",
            text=["1" if explicit else "2"],
        )
    )


def _load_cover(cover_path: Optional[str | Path]) -> tuple[Optional[bytes], str]:
    if not cover_path:
        return None, ""
    p = Path(cover_path)
    if not p.is_file() or p.stat().st_size > _MAX_ART_BYTES:
        return None, ""
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return p.read_bytes(), mime


def tag_file(
    path: str | Path,
    *,
    title: str,
    artist: str,
    album: str = "",
    track_number: Optional[int] = None,
    year: Optional[str] = None,
    cover_path: Optional[str | Path] = None,
    tag_format: str = "id3",
    explicit: Optional[bool] = None,
) -> None:
    """Write metadata for the given file in a format-appropriate way.

    ``explicit`` writes the advisory rating players use to show an "E" badge
    (ID3 ``TXXX:ITUNESADVISORY``, MP4 ``rtng``, ASF ``WM/ParentalRating``,
    Vorbis ``ITUNESADVISORY``).  ``None`` leaves the file unrated rather than
    claiming it is clean, and clears any advisory left by an earlier tag write,
    so re-tagging a file is idempotent.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(p)
    title = clean_title(title) or title
    cover_data, cover_mime = _load_cover(cover_path)

    fmt = (tag_format or "").lower()
    if fmt == "id3" or p.suffix.lower() == ".mp3":
        _tag_id3(p, title, artist, album, track_number, year, cover_data, cover_mime, explicit)
    elif fmt in ("mp4", "aac", "m4a") or p.suffix.lower() in (".m4a", ".mp4", ".aac"):
        _tag_mp4(p, title, artist, album, track_number, year, cover_data, explicit)
    elif fmt == "asf" or p.suffix.lower() == ".wma":
        _tag_asf(p, title, artist, album, track_number, year, explicit)
    elif fmt in ("flac", "vorbis") or p.suffix.lower() in (".flac", ".ogg", ".opus"):
        _tag_vorbis(p, title, artist, album, track_number, year, cover_data, cover_mime, explicit)
    else:
        # Unknown target: try the generic easy interface.
        _tag_generic(p, title, artist, album, track_number, year)


def _tag_id3(p, title, artist, album, track_number, year, cover_data, cover_mime, explicit=None) -> None:
    from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, TRCK

    try:
        tags = ID3(str(p))
    except Exception:
        tags = ID3()

    tags.delall("TIT2")
    tags.delall("TPE1")
    tags.delall("TALB")
    tags.delall("TRCK")
    tags.delall("TDRC")
    tags.delall("APIC")

    tags.add(TIT2(encoding=1, text=[title]))
    tags.add(TPE1(encoding=1, text=[artist]))
    if album:
        tags.add(TALB(encoding=1, text=[album]))
    if track_number:
        tags.add(TRCK(encoding=1, text=[str(int(track_number))]))
    if year:
        tags.add(TDRC(encoding=1, text=[str(year)]))
    if cover_data:
        tags.add(
            APIC(encoding=3, mime=cover_mime or "image/jpeg", type=3, desc="Cover", data=cover_data)
        )
    _write_advisory_id3(tags, explicit)

    # v2_version=3 -> ID3v2.3 (safe for older head units); v1=2 -> also write ID3v1.1.
    tags.save(str(p), v1=2, v2_version=3)


def _tag_mp4(p, title, artist, album, track_number, year, cover_data, explicit=None) -> None:
    from mutagen.mp4 import MP4, MP4Cover

    audio = MP4(str(p))
    if audio.tags is None:
        audio.add_tags()
    audio["\xa9nam"] = [title]
    audio["\xa9ART"] = [artist]
    if album:
        audio["\xa9alb"] = [album]
    if track_number:
        audio["trkn"] = [(int(track_number), 0)]
    if year:
        audio["\xa9day"] = [str(year)]
    if cover_data:
        audio["covr"] = [MP4Cover(cover_data, imageformat=MP4Cover.FORMAT_JPEG)]
    if explicit is not None:
        # iTunes/QuickTime advisory: 1 = explicit, 2 = clean.
        audio["rtng"] = [1 if explicit else 2]
    else:
        audio.pop("rtng", None)
    audio.save()


def _tag_asf(p, title, artist, album, track_number, year, explicit=None) -> None:
    from mutagen.asf import ASF

    audio = ASF(str(p))
    if audio.tags is None:
        audio.add_tags()
    audio["Title"] = [title]
    audio["Author"] = [artist]
    if album:
        audio["WM/AlbumTitle"] = [album]
    if track_number:
        audio["WM/TrackNumber"] = [str(int(track_number))]
    if year:
        audio["WM/Year"] = [str(year)]
    if explicit is not None:
        audio["WM/ParentalRating"] = ["Explicit" if explicit else "Clean"]
    else:
        try:
            del audio["WM/ParentalRating"]
        except KeyError:
            pass
    audio.save()


def _tag_vorbis(p, title, artist, album, track_number, year, cover_data, cover_mime, explicit=None) -> None:
    from mutagen.flac import FLAC, Picture

    audio = FLAC(str(p)) if p.suffix.lower() == ".flac" else None
    if audio is None:  # ogg/opus — generic easy tags
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(p))
        if audio is None:
            raise ValueError(f"Unsupported file: {p}")
        audio["title"] = title
        audio["artist"] = artist
        if album:
            audio["album"] = album
        if track_number:
            audio["tracknumber"] = str(int(track_number))
        if explicit is not None:
            audio["ITUNESADVISORY"] = "1" if explicit else "2"
        elif "ITUNESADVISORY" in audio:
            del audio["ITUNESADVISORY"]
        audio.save()
        return

    audio["title"] = title
    audio["artist"] = artist
    if album:
        audio["album"] = album
    if track_number:
        audio["tracknumber"] = str(int(track_number))
    if year:
        audio["date"] = str(year)
    if cover_data:
        pic = Picture()
        pic.type = 3
        pic.mime = cover_mime or "image/jpeg"
        pic.desc = "Cover"
        pic.data = cover_data
        audio.clear_pictures()
        audio.add_picture(pic)
    if explicit is not None:
        audio["ITUNESADVISORY"] = "1" if explicit else "2"
    elif "ITUNESADVISORY" in audio:
        del audio["ITUNESADVISORY"]
    audio.save()


def _tag_generic(p, title, artist, album, track_number, year) -> None:
    from mutagen import File as MutagenFile

    audio = MutagenFile(str(p), easy=True)
    if audio is None:
        return
    if audio.tags is None:
        audio.add_tags()
    audio["title"] = title
    audio["artist"] = artist
    if album:
        audio["album"] = album
    if track_number:
        audio["tracknumber"] = str(int(track_number))
    if year:
        audio["date"] = str(year)
    audio.save()
