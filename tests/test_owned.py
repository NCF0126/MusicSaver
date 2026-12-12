"""Tests for the persistent ownership manifest and its CSV importer."""

from __future__ import annotations

import json

import pytest

from engine import owned


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Point every manifest operation at a throwaway state directory."""
    state_dir = tmp_path / "state"
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(state_dir))
    return state_dir


def _rows():
    return [
        {"artist": "Kendrick Lamar", "title": "wacced out murals", "album": "GNX"},
        {"artist": "Kendrick Lamar", "title": "squabble up", "album": "GNX"},
        {"artist": "", "title": "No Artist", "album": ""},
        {"artist": "No Title", "title": "", "album": ""},
    ]


def test_merge_adds_new_rows_and_reports_duplicates_on_a_second_call(state):
    first = owned.merge(_rows(), "vlc-xspf-2026-11-28")
    assert first == {"added": 2, "duplicate": 0, "skipped": 2, "total": 4}

    registry = owned.load()
    assert registry.count == 2
    assert registry.sources == ["vlc-xspf-2026-11-28"]
    assert registry.contains("Kendrick Lamar", "wacced out murals")
    assert registry.updated_at is not None

    second = owned.merge(_rows(), "vlc-xspf-2026-11-28")
    assert second == {"added": 0, "duplicate": 2, "skipped": 2, "total": 4}
    assert owned.load().count == 2


def test_merge_uses_the_shared_song_identity(state):
    owned.merge([{"artist": "Artist", "title": "Song (Official Video)"}], "one")
    result = owned.merge([{"artist": " ARTIST ", "title": "Song"}], "two")
    assert result["duplicate"] == 1
    assert owned.load().count == 1


def test_registry_file_is_versioned_and_stably_ordered(state):
    owned.merge(_rows()[:2], "src")
    data = json.loads((state / "owned.json").read_text(encoding="utf-8"))

    assert data["version"] == 1
    assert data["updated_at"] is not None
    keys = [track["song_key"] for track in data["tracks"]]
    assert keys == sorted(keys)
    for track in data["tracks"]:
        assert set(track) == {"song_key", "artist", "title", "album", "source"}
        assert track["source"] == "src"


def test_corrupt_or_missing_registry_loads_empty(state):
    missing = owned.load()
    assert missing.count == 0
    assert missing.keys == set()
    assert missing.sources == []

    path = state / "owned.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert owned.load().count == 0

    path.write_text(json.dumps({"version": 1, "tracks": "nope"}), encoding="utf-8")
    assert owned.load().count == 0

    path.write_text(
        json.dumps({"version": 1, "tracks": [{"title": "no artist"}]}),
        encoding="utf-8",
    )
    assert owned.load().count == 0


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_csv_import_handles_label_only_and_artist_title_columns(
    state, tmp_path, capsys
):
    from scripts import import_owned_csv as cli

    labels = _write(
        tmp_path / "labels.csv",
        "label\nArtist One - First Song\nArtist Two - Second Song\n",
    )
    assert cli.main([str(labels), "--source", "export"]) == 0
    assert capsys.readouterr().out.strip() == "added=2 duplicate=0 skipped=0 total=2"

    columns = _write(
        tmp_path / "columns.csv",
        "artist,title,album\nArtist One,First Song,Album\nArtist Three,Third Song,Album\n",
    )
    assert cli.main([str(columns), "--source", "export"]) == 0
    assert capsys.readouterr().out.strip() == "added=1 duplicate=1 skipped=0 total=2"
    assert owned.load().count == 3

    # Idempotent across a second run: nothing is added, everything is duplicate.
    assert cli.main([str(labels), "--source", "export"]) == 0
    assert capsys.readouterr().out.strip() == "added=0 duplicate=2 skipped=0 total=2"


def test_csv_import_dry_run_writes_nothing(state, tmp_path, capsys):
    from scripts import import_owned_csv as cli

    labels = _write(tmp_path / "labels.csv", "label\nArtist - Song\n")
    assert cli.main([str(labels), "--source", "export", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == "added=1 duplicate=0 skipped=0 total=1"
    assert not (state / "owned.json").exists()
    assert owned.load().count == 0


def test_csv_import_skips_rows_without_artist_or_title(state, tmp_path, capsys):
    from scripts import import_owned_csv as cli

    labels = _write(tmp_path / "labels.csv", "label\nOnly A Title\nArtist - Good Song\n")
    assert cli.main([str(labels), "--source", "export"]) == 0
    assert capsys.readouterr().out.strip() == "added=1 duplicate=0 skipped=1 total=2"
    assert owned.load().count == 1
