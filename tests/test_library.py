"""Tests for engine/library.py: scan, search, cache, and path-safe previews."""

import shutil
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from engine import library
from engine.tagger import tag_file


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Every test starts (and ends) with an empty index cache."""
    library.clear_cache()
    yield
    library.clear_cache()


@pytest.fixture(scope="session")
def tone_files(tmp_path_factory):
    """One WAV and one MP3, built with ffmpeg exactly like ``wav_file``."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    base = tmp_path_factory.mktemp("library-media")
    wav = base / "tone.wav"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-ar", "44100", "-ac", "2", str(wav),
        ],
        check=True,
        capture_output=True,
    )
    mp3 = base / "tone.mp3"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-ar", "44100", "-ac", "2", "-b:a", "192k", str(mp3),
        ],
        check=True,
        capture_output=True,
    )
    return wav, mp3


def _place(root: Path, source: Path, rel: str) -> Path:
    """Copy *source* into *root* at *rel*, creating parent folders."""
    dest = root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest)
    return dest


def _library(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------


def test_scan_untagged_wav_uses_filename_then_folder_fallback(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "Artist One - Song One.wav")
    _place(root, wav, "Some Folder/Untitled.wav")

    rows = {row["rel"]: row for row in library.scan(root)}

    assert set(rows) == {"Artist One - Song One.wav", "Some Folder/Untitled.wav"}
    filename = rows["Artist One - Song One.wav"]
    assert filename["title"] == "Song One"
    assert filename["artist"] == "Artist One"
    assert filename["album"] == ""
    assert filename["ext"] == ".wav"
    assert filename["duration_s"] == pytest.approx(1.0, abs=0.1)
    assert filename["size_bytes"] == (root / "Artist One - Song One.wav").stat().st_size
    assert filename["bitrate"] is None or filename["bitrate"] > 0

    folder = rows["Some Folder/Untitled.wav"]
    assert folder["title"] == "Untitled"
    assert folder["artist"] == "Some Folder"
    assert folder["rel"] == "Some Folder/Untitled.wav"  # POSIX separators
    assert "\\" not in folder["rel"]


def test_scan_tagged_mp3_reads_title_artist_album(tmp_path, tone_files):
    _wav, mp3 = tone_files
    root = _library(tmp_path)
    path = _place(root, mp3, "Tagged Folder/whatever.mp3")
    tag_file(path, title="Tagged Title", artist="Tagged Artist", album="Tagged Album")

    rows = library.scan(root)

    assert len(rows) == 1
    row = rows[0]
    assert row["rel"] == "Tagged Folder/whatever.mp3"
    assert row["title"] == "Tagged Title"
    assert row["artist"] == "Tagged Artist"
    assert row["album"] == "Tagged Album"
    assert row["ext"] == ".mp3"
    assert row["duration_s"] == pytest.approx(1.0, abs=0.2)
    assert row["bitrate"] is not None and row["bitrate"] > 100_000
    assert row["size_bytes"] > 0


def test_scan_skips_hidden_directories_and_non_audio(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "Visible.wav")
    _place(root, wav, ".hidden/Hidden.wav")
    _place(root, wav, ".hidden/nested/Deep.wav")
    (root / "notes.txt").write_text("not audio", encoding="utf-8")

    assert [row["rel"] for row in library.scan(root)] == ["Visible.wav"]


def test_scan_missing_or_invalid_root_is_empty(tmp_path):
    assert library.scan(tmp_path / "missing") == []

    file_root = tmp_path / "not-a-dir.txt"
    file_root.write_text("x", encoding="utf-8")
    assert library.scan(file_root) == []
    assert library.scan("") == []
    assert library.scan(None) == []


def test_scan_caps_how_many_files_are_read(tmp_path, monkeypatch):
    paths = [Path(f"/virtual/{index}.mp3") for index in range(library.SCAN_LIMIT + 25)]
    monkeypatch.setattr(library, "iter_audio", lambda _root: paths)
    monkeypatch.setattr(
        library,
        "_row_for",
        lambda path, _root: {
            "rel": path.name, "title": path.stem, "artist": "", "album": "",
            "duration_s": None, "size_bytes": 0, "ext": ".mp3", "bitrate": None,
        },
    )

    rows = library.scan(tmp_path)

    assert len(rows) == library.SCAN_LIMIT


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_search_blank_query_returns_first_rows(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    for rel in ("A - One.wav", "B - Two.wav", "C - Three.wav"):
        _place(root, wav, rel)

    scan_order = [row["rel"] for row in library.scan(root)]
    result = library.search(root, "   ", limit=2)

    assert result["cached"] is True
    assert result["total"] == 3
    assert [row["rel"] for row in result["results"]] == scan_order[:2]
    assert result["root"] == str(root.resolve())

    blank = library.search(root, "")
    assert blank["total"] == 3
    assert len(blank["results"]) == 3


def test_search_matches_normalised_tokens_across_fields(tmp_path, tone_files):
    wav, mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "Alpha Artist - First Song.wav")
    _place(root, wav, "Beta Folder/Other Artist - Second Track.wav")
    tagged = _place(root, mp3, "tagged.mp3")
    tag_file(tagged, title="Tagged Title", artist="Tagged Artist", album="Tagged Album")

    def rels(query):
        return [row["rel"] for row in library.search(root, query)["results"]]

    assert rels("tagged title") == ["tagged.mp3"]           # title tag
    assert rels("TAGGED-ARTIST") == ["tagged.mp3"]          # artist, punctuation
    assert rels("TAGGED-ALBUM") == ["tagged.mp3"]           # album tag
    assert rels("first alpha") == ["Alpha Artist - First Song.wav"]  # token order
    assert rels("SECOND track") == ["Beta Folder/Other Artist - Second Track.wav"]
    assert rels("beta folder") == ["Beta Folder/Other Artist - Second Track.wav"]
    assert rels("nothing like this") == []


def test_search_clamps_limit_between_one_and_one_hundred(tmp_path, tone_files, monkeypatch):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    for index in range(3):
        _place(root, wav, f"Artist - Song {index}.wav")

    low = library.search(root, "", limit=2)
    assert len(low["results"]) == 2
    assert low["total"] == 3

    assert len(library.search(root, "", limit=0)["results"]) == 1
    assert len(library.search(root, "", limit=-50)["results"]) == 1
    assert len(library.search(root, "", limit="not-a-number")["results"]) == 3

    many_rows = [
        {
            "rel": f"Artist - Song {index}.wav",
            "title": f"Song {index}",
            "artist": "Artist",
            "album": "",
            "duration_s": 1.0,
            "size_bytes": 1,
            "ext": ".wav",
            "bitrate": None,
        }
        for index in range(150)
    ]
    monkeypatch.setattr(
        library, "_index_for", lambda _root: (many_rows, [""] * 150, False)
    )
    high = library.search(root, "", limit=10_000)
    assert len(high["results"]) == library.MAX_LIMIT == 100
    assert high["total"] == 150


def test_search_rows_carry_library_id_and_encoded_preview_url(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "Some Folder/Artist One - Song One.wav")

    result = library.search(root, "song one")
    row = result["results"][0]

    assert row["id"] == f"library:{row['rel']}"
    assert row["audio_url"].startswith("/api/library/preview?")
    split = urllib.parse.urlsplit(row["audio_url"])
    assert split.path == "/api/library/preview"
    params = urllib.parse.parse_qs(split.query)
    assert params["root"] == [str(root.resolve())]
    assert params["path"] == ["Some Folder/Artist One - Song One.wav"]
    assert " " not in split.query
    assert result["root"] == str(root.resolve())


def test_cache_reuse_and_invalidate(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "A - One.wav")

    first = library.search(root, "")
    assert first["cached"] is False
    assert first["total"] == 1

    second = library.search(root, "")
    assert second["cached"] is True
    assert second["total"] == 1

    other_root = tmp_path / "other-library"
    other_root.mkdir()
    _place(other_root, wav, "C - Three.wav")
    other = library.search(other_root, "")
    assert other["cached"] is False  # the cache is keyed by resolved root
    assert other["total"] == 1

    _place(root, wav, "B - Two.wav")
    assert library.search(root, "")["total"] == 1  # still served from the cache

    library.invalidate(root)
    fresh = library.search(root, "")
    assert fresh["cached"] is False
    assert fresh["total"] == 2
    assert len(library.scan(root)) == 2


def test_clear_cache_forces_a_rescan(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "A - One.wav")

    assert library.search(root, "")["cached"] is False
    assert library.search(root, "")["cached"] is True

    library.clear_cache()
    assert library.search(root, "")["cached"] is False
    assert library.search(root, "")["cached"] is True

    library.invalidate()  # no argument clears every root
    assert library.search(root, "")["cached"] is False


def test_search_missing_root_is_an_empty_result(tmp_path):
    missing = tmp_path / "missing"
    result = library.search(missing, "anything")
    assert result == {
        "results": [],
        "total": 0,
        "root": str(missing.resolve()),
        "cached": False,
    }
    assert library.search("", "x") == {"results": [], "total": 0, "root": "", "cached": False}


# ---------------------------------------------------------------------------
# resolve_audio (preview path guard)
# ---------------------------------------------------------------------------


def test_resolve_audio_accepts_real_files_inside_root(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    nested = _place(root, wav, "Sub Folder/Artist - Song.wav")
    upper = _place(root, wav, "SHOUT.WAV")

    assert library.resolve_audio(root, "Sub Folder/Artist - Song.wav") == nested.resolve()
    assert library.resolve_audio(root, "SHOUT.WAV") == upper.resolve()
    assert library.resolve_audio(str(root), "SHOUT.WAV") == upper.resolve()


def test_resolve_audio_accepts_a_symlink_that_stays_inside_root(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    real = _place(root, wav, "real.wav")
    link = root / "alias.wav"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks not supported")

    assert library.resolve_audio(root, "alias.wav") == real.resolve()


def test_resolve_audio_rejects_bad_paths(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    _place(root, wav, "Outside.wav")
    (root / "notes.txt").write_text("not audio", encoding="utf-8")
    (root / "folder.wav").mkdir()
    absolute = str((root / "Outside.wav").resolve())

    cases = [
        ("", "required"),
        ("   ", "required"),
        (None, "required"),
        ("../x.wav", "may not contain"),
        ("nested/../../Outside.wav", "may not contain"),
        (absolute, "must be relative"),
        ("/etc/passwd.mp3", "must be relative"),
        ("notes.txt", "not an audio file"),
        ("no-suffix", "not an audio file"),
        ("missing.wav", "does not exist"),
        ("bad\x00name.wav", "null byte"),
        ("folder.wav", "not a file"),
    ]
    for rel, fragment in cases:
        with pytest.raises(ValueError, match=fragment):
            library.resolve_audio(root, rel)


def test_resolve_audio_rejects_symlinks_that_escape_root(tmp_path, tone_files):
    wav, _mp3 = tone_files
    root = _library(tmp_path)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret = outside_dir / "secret.wav"
    shutil.copy2(wav, secret)
    try:
        (root / "link.wav").symlink_to(secret)
        (root / "linkdir").symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported")

    for rel in ("link.wav", "linkdir/secret.wav"):
        with pytest.raises(ValueError, match="escapes the library root"):
            library.resolve_audio(root, rel)


def test_resolve_audio_rejects_invalid_roots(tmp_path, tone_files):
    wav, _mp3 = tone_files
    real_root = _library(tmp_path)
    _place(real_root, wav, "Song.wav")
    file_root = tmp_path / "root.txt"
    file_root.write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="root is required"):
        library.resolve_audio("", "Song.wav")
    with pytest.raises(ValueError, match="root is required"):
        library.resolve_audio(None, "Song.wav")
    with pytest.raises(ValueError, match="does not exist"):
        library.resolve_audio(tmp_path / "missing", "Song.wav")
    with pytest.raises(ValueError, match="not a directory"):
        library.resolve_audio(file_root, "Song.wav")
