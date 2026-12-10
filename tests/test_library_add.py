"""Tests for POST /api/library/add: mapping, validation, dedupe, job config."""

import pytest

import engine.models
from app.main import track_from_row


@pytest.fixture
def job_manager(monkeypatch):
    """A JobManager whose runner never starts (no download, no conversion).

    Returns ``(manager, started)``; tests inspect ``started[0].config`` or
    ``manager.get(job_id).config`` to verify the JobConfig the endpoint built.
    """
    import app.main as main

    manager = main.JobManager()
    started = []
    monkeypatch.setattr(manager, "start", started.append)
    monkeypatch.setattr(main, "manager", manager)
    return manager, started


def _row(**overrides):
    row = {
        "id": "itunes:1779874708",
        "title": "wacced out murals",
        "artist": "Kendrick Lamar",
        "album": "GNX",
        "track_number": 1,
        "disc_number": 1,
        "year": 2024,
        "duration_s": 206,
        "genre": "Hip-Hop/Rap",
        "explicit": True,
        "artwork_url": "https://is1-ssl.mzstatic.com/x/600x600bb.jpg",
        "preview_url": "https://audio-ssl.itunes.apple.com/x.m4a",
        "isrc": "USUM72412345",
        "source": "itunes",
    }
    row.update(overrides)
    return row


def test_row_to_track_mapping():
    track = track_from_row(_row(), row_index=3)
    assert isinstance(track, engine.models.Track)
    assert track.title == "wacced out murals"
    assert track.artist == "Kendrick Lamar"
    assert track.album == "GNX"
    assert track.track_number == 1
    assert track.disc_number == 1
    # Track.year is a string in the existing model.
    assert track.year == "2024"
    assert track.source_ref == "itunes:1779874708"
    assert track.row_index == 3
    assert track.explicit is True


def test_row_to_track_tolerates_missing_and_odd_fields():
    track = track_from_row({"title": "  Song  ", "artist": "Artist", "year": ""}, 1)
    assert track.title == "Song"
    assert track.album == ""
    assert track.track_number is None
    assert track.year is None
    assert track.source_ref is None
    assert track.explicit is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"items": None},
        {"items": []},
        {"items": "not-a-list"},
        {"items": {"title": "x"}},
    ],
)
def test_empty_or_invalid_payload_is_400(client, body):
    resp = client.post("/api/library/add", json=body)
    assert resp.status_code == 400, resp.text


def test_unknown_preset_is_400(client):
    resp = client.post(
        "/api/library/add",
        json={"items": [_row()], "preset": "does-not-exist"},
    )
    assert resp.status_code == 400
    assert "Unknown preset" in resp.text


def test_missing_artist_is_skipped_with_a_reason(client, job_manager):
    manager, started = job_manager
    resp = client.post(
        "/api/library/add",
        json={
            "items": [
                _row(id="itunes:1", title="No Artist Song", artist=""),
                _row(id="itunes:2", title="Good Song", artist="Good Artist"),
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["accepted"] == 1
    assert body["skipped"] == [
        {"label": "No Artist Song", "reason": "missing artist"}
    ]
    job = manager.get(body["job_id"])
    assert job is not None
    assert [track.title for track in job.config.tracks] == ["Good Song"]
    assert len(started) == 1


def test_owned_library_key_is_skipped(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, started = job_manager
    output = tmp_path / "output"
    owned = output / "All Songs" / "Kendrick Lamar" / "wacced out murals.mp3"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"")
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", output)

    resp = client.post("/api/library/add", json={"items": [_row()]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["accepted"] == 0
    assert body["job_id"] is None
    assert body["skipped"] == [
        {"label": "Kendrick Lamar - wacced out murals", "reason": "already in library"}
    ]
    assert started == []


def test_force_bypasses_the_owned_check(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, started = job_manager
    output = tmp_path / "output"
    owned = output / "All Songs" / "Kendrick Lamar" / "wacced out murals.mp3"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"")
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", output)

    resp = client.post(
        "/api/library/add", json={"items": [_row()], "force": True}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["accepted"] == 1
    assert body["skipped"] == []
    assert body["job_id"] is not None
    assert len(started) == 1


def test_job_config_never_transfers_to_usb(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, _started = job_manager
    output = tmp_path / "output"
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", output)

    resp = client.post("/api/library/add", json={"items": [_row()]})
    assert resp.status_code == 200, resp.text
    job = manager.get(resp.json()["job_id"])
    assert job is not None
    config = job.config
    assert config.transfer_to_usb is False
    assert config.enable_download is True
    assert config.skip_existing is True
    assert config.dedupe is True
    assert config.apply_curation is False
    assert config.preset_id == "acura-tsx-2011"
    assert config.source_dir == str(output)
    assert config.output_dir == str(output)
    assert config.tracks[0].source_ref == "itunes:1779874708"


# ---------------------------------------------------------------------------
# Perceptual quality chooser: an explicit selection overrides the named preset
# ---------------------------------------------------------------------------


def test_quality_override_sets_the_job_config(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, started = job_manager
    output = tmp_path / "output"
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", output)

    resp = client.post(
        "/api/library/add",
        json={
            "items": [_row()],
            "quality": {"codec": "wma", "bitrate_kbps": 192, "sample_rate": 44100},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    job = manager.get(body["job_id"])
    assert job is not None and started == [job]

    override = job.config.preset_override
    assert override is not None
    assert override.id == "custom-wma-192-44100"
    assert override.extension == "wma"
    assert override.codec == "wmav2"
    assert override.bitrate == "192k"
    assert override.tag_format == "asf"

    spec = job.config.audio_spec
    assert spec["codec"] == "wmav2"
    assert spec["extension"] == "wma"
    assert spec["bitrate_kbps"] == 192
    assert spec["sample_rate"] == 44100
    assert spec["channels"] == 2
    assert job.config.preset_id == override.id
    assert body["audio"] == spec


def test_quality_with_only_a_codec_uses_the_recommended_tier(
    client, job_manager, monkeypatch, tmp_path
):
    import app.main as main

    manager, _started = job_manager
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", tmp_path / "output")

    resp = client.post(
        "/api/library/add",
        json={"items": [_row()], "quality": {"codec": "aac"}},
    )
    assert resp.status_code == 200, resp.text
    job = manager.get(resp.json()["job_id"])
    assert job.config.preset_override.bitrate == "256k"
    assert job.config.preset_override.sample_rate == 44100


def test_quality_override_can_target_an_iphone(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, _started = job_manager
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", tmp_path / "output")

    resp = client.post(
        "/api/library/add",
        json={
            "items": [_row()],
            "quality": {
                "target": "iphone",
                "codec": "aac",
                "bitrate_kbps": 256,
                "sample_rate": 44100,
            },
        },
    )
    assert resp.status_code == 200, resp.text
    job = manager.get(resp.json()["job_id"])
    override = job.config.preset_override
    assert override is not None and override.extension == "m4a"
    assert job.config.audio_spec["target"] == "iphone"
    assert resp.json()["audio"]["target"] == "iphone"


@pytest.mark.parametrize(
    "quality, expected",
    [
        ({"codec": "mp3", "bitrate_kbps": 320}, "ceiling"),
        ({"codec": "mp3", "sample_rate": 96000}, "ceiling"),
        ({"codec": "wma", "bitrate_kbps": 256}, "WMA"),
        ({"codec": "wma", "sample_rate": 48000}, "not offered"),
        ({"codec": "flac"}, "Lossless"),
        ({"codec": "wma", "target": "iphone"}, "not offered for"),
        ({"codec": "aac", "target": "tape-deck"}, "Unknown playback target"),
        ({"bitrate_kbps": 192}, "codec is required"),
        ({}, "quality.codec is required"),
    ],
)
def test_invalid_quality_is_400(client, job_manager, quality, expected):
    _manager, started = job_manager
    resp = client.post(
        "/api/library/add",
        json={"items": [_row()], "quality": quality},
    )
    assert resp.status_code == 400, resp.text
    assert expected in resp.json()["detail"]
    assert started == []


def test_named_preset_keeps_working_without_quality(client, job_manager, monkeypatch, tmp_path):
    import app.main as main

    manager, _started = job_manager
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", tmp_path / "output")

    resp = client.post(
        "/api/library/add",
        json={"items": [_row()], "preset": "acura-tsx-2011-safe"},
    )
    assert resp.status_code == 200, resp.text
    job = manager.get(resp.json()["job_id"])
    assert job.config.preset_override is None
    assert job.config.preset_id == "acura-tsx-2011-safe"
    assert job.config.audio_spec["bitrate"] == "192k"
