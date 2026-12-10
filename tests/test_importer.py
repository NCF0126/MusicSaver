import pytest

from engine.importer import CSVFormatError, detect_columns, load_tracks


def test_spotify_columns():
    csv = "id,name,artist,album\ni.abc,A Song,Artist Name,Album X\n"
    result = load_tracks(csv.encode())
    assert len(result.tracks) == 1
    t = result.tracks[0]
    assert (t.title, t.artist, t.album) == ("A Song", "Artist Name", "Album X")
    assert result.column_map["title"] == "name"


def test_apple_columns():
    csv = "Name,Artist,Album,Track Number\nHello,World,Album,3\n"
    result = load_tracks(csv)
    assert result.tracks[0].track_number == 3


def test_bom_is_stripped():
    csv = "\ufeffname,artist\nA,B\n".encode("utf-8")
    result = load_tracks(csv)
    assert result.tracks[0].title == "A"


def test_dedupe_and_skip():
    csv = "name,artist\nA,B\nA,B\n,C\n"
    result = load_tracks(csv)
    assert len(result.tracks) == 1
    reasons = [s["reason"] for s in result.skipped]
    assert "duplicate of an earlier row" in reasons
    assert "missing title" in reasons


def test_missing_columns_raises():
    with pytest.raises(CSVFormatError):
        load_tracks(b"foo,bar\n1,2\n")


def test_featured_artist_split():
    csv = "name,artist\nSong (feat. Other),Main Artist\n"
    result = load_tracks(csv)
    t = result.tracks[0]
    assert t.artist == "Main Artist"
    assert any("Other" in f for f in t.features)


def test_detect_columns_directly():
    cols = detect_columns(["id", "name", "artist", "album"])
    assert cols["title"] == "name"
    assert cols["artist"] == "artist"
