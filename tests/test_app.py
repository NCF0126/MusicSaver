import shutil
import time
from pathlib import Path

import pytest


def test_health(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["ffmpeg"] is True


def test_presets_endpoint(client):
    body = client.get("/api/presets").json()
    ids = {p["id"] for p in body["presets"]}
    assert "acura-tsx-2011" in ids
    assert body["default"] == "acura-tsx-2011"


def test_inspect_rejects_bad_csv(client):
    resp = client.post("/api/inspect", files={"csv": ("x.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert resp.status_code == 400


def test_api_job_end_to_end(client, wav_file, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")
    csv_bytes = b"name,artist,album,track number\nSong,Artist,Album,1\n"

    inspected = client.post("/api/inspect", files={"csv": ("x.csv", csv_bytes, "text/csv")})
    assert inspected.status_code == 200
    assert inspected.json()["summary"]["tracks"] == 1

    resp = client.post(
        "/api/jobs",
        files={"csv": ("x.csv", csv_bytes, "text/csv")},
        data={
            "source_dir": str(lib),
            "output_dir": str(tmp_path / "out"),
            "preset": "acura-tsx-2011",
            "enable_download": "false",
            "transfer_to_usb": "false",
        },
    )
    assert resp.status_code == 200
    job_id = resp.json()["job_id"]

    status = {}
    for _ in range(150):
        status = client.get(f"/api/jobs/{job_id}").json()
        if status["status"] in ("completed", "failed"):
            break
        time.sleep(0.1)

    assert status.get("status") == "completed", status
    assert status["completed"] == 1
    out = Path(status["results"][0]["output_path"])
    assert out.is_file()
    assert out.name == "01 - Song.mp3"


def test_inspect_accepts_plain_manifest(client, tmp_path):
    manifest = tmp_path / "manifest_final.txt"
    manifest.write_text("Kendrick Lamar - A.D.H.D\n", encoding="utf-8")
    resp = client.post("/api/inspect", data={"csv_path": str(manifest)})
    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"]["tracks"] == 1


# ---------------------------------------------------------------------------
# Curation is one switch: apply_curation=false must disable *all* curation,
# including the blocked_genres filter (which silently dropped 38 of 1,386 rows
# from a rebuild that had curation off).
# ---------------------------------------------------------------------------


def _post_job(client, monkeypatch, csv_bytes, data):
    """Create a job with its runner stubbed: no conversion, no network, no files."""
    import app.main as main

    manager = main.JobManager()
    started = []
    monkeypatch.setattr(manager, "start", started.append)
    monkeypatch.setattr(main, "manager", manager)
    payload = {
        "preset": "acura-tsx-2011",
        "enable_download": "false",
        "transfer_to_usb": "false",
        **data,
    }
    resp = client.post(
        "/api/jobs", files={"csv": ("x.csv", csv_bytes, "text/csv")}, data=payload
    )
    return resp, manager, started


def test_apply_curation_off_clears_blocked_genres(client, monkeypatch):
    from engine.curate import load_config

    assert load_config().blocked_genres, "curation.yaml should configure a blocked genre"

    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"apply_curation": "false", "source_dir": "", "output_dir": ""},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # The job itself carries no curation filter at all.
    job = manager.get(body["job_id"])
    assert job is not None and started == [job]
    assert job.config.apply_curation is False
    assert job.config.blocked_genres == []
    assert job.config.curated_out == 0

    curation = body["curation"]
    assert curation["applied"] is False
    assert curation["dropped"] == 0
    assert curation["blocked_genres"] == []  # nothing active
    assert curation["blocked_genres_active"] is False
    # The configured rules are reported as ignored, never as applied.
    assert curation["ignored_blocked_genres"] == list(load_config().blocked_genres)
    assert "curation is off" in curation["note"]

    # The status payload a client polls is truthful too.
    assert job.summary()["curation"] == {
        "applied": False,
        "blocked_genres": [],
        "curated_out": 0,
    }


def test_apply_curation_on_keeps_blocked_genres(client, monkeypatch):
    from engine.curate import load_config

    expected = list(load_config().blocked_genres)
    resp, manager, _ = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"source_dir": "", "output_dir": ""},  # apply_curation defaults to true
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    job = manager.get(body["job_id"])
    assert job.config.apply_curation is True
    assert job.config.blocked_genres == expected

    curation = body["curation"]
    assert curation["applied"] is True
    assert curation["blocked_genres"] == expected
    assert curation["blocked_genres_active"] is True
    assert curation["ignored_blocked_genres"] == []
    assert curation["note"] == ""


def test_apply_curation_off_keeps_keyword_matched_rows(client, monkeypatch):
    """With the switch off, no curation rule may drop a row — keyword rules too."""
    csv_bytes = b"name,artist\nFiller Song (Extended Mix),Artist\n"

    on, _, _ = _post_job(
        client,
        monkeypatch,
        csv_bytes,
        {"source_dir": "", "output_dir": ""},
    )
    # Every row matched curation -> the API refuses instead of silently shipping
    # an empty playlist.
    assert on.status_code == 400
    assert "curation removed every track" in on.json()["detail"]

    off, manager, _ = _post_job(
        client,
        monkeypatch,
        csv_bytes,
        {"apply_curation": "false", "source_dir": "", "output_dir": ""},
    )
    assert off.status_code == 200, off.text
    body = off.json()
    job = manager.get(body["job_id"])
    assert [t.label() for t in job.config.tracks] == ["Artist - Filler Song (Extended Mix)"]
    assert body["curation"]["dropped"] == 0


# ---------------------------------------------------------------------------
# The offline ownership manifest: a track owned on an offline laptop must still
# be skipped, and the manifest must be visible through /api/owned and /api/health.
# ---------------------------------------------------------------------------


@pytest.fixture
def manifest_state(tmp_path, monkeypatch):
    """A private state dir so tests never touch the real ``.state/owned.json``."""
    path = tmp_path / "state"
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(path))
    return path


@pytest.fixture
def stub_manager(monkeypatch):
    """A JobManager whose runner never starts (no download, no conversion)."""
    import app.main as main

    manager = main.JobManager()
    started = []
    monkeypatch.setattr(manager, "start", started.append)
    monkeypatch.setattr(main, "manager", manager)
    return manager, started


def _manifest_row(**overrides):
    row = {
        "id": "itunes:1779874708",
        "title": "wacced out murals",
        "artist": "Kendrick Lamar",
        "album": "GNX",
    }
    row.update(overrides)
    return row


def test_library_add_skips_a_manifest_owned_track(
    client, stub_manager, manifest_state
):
    from engine import owned

    owned.merge(
        [{"artist": "Kendrick Lamar", "title": "wacced out murals", "album": "GNX"}],
        "vlc-xspf-2026-11-28",
    )
    manager, started = stub_manager

    resp = client.post("/api/library/add", json={"items": [_manifest_row()]})
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["accepted"] == 0
    assert body["job_id"] is None
    assert body["skipped"] == [
        {
            "label": "Kendrick Lamar - wacced out murals",
            "reason": "already owned",
            "source": "manifest",
        }
    ]
    assert manager.jobs == {}
    assert started == []


def test_library_add_force_overrides_the_manifest(
    client, stub_manager, manifest_state
):
    from engine import owned

    owned.merge(
        [{"artist": "Kendrick Lamar", "title": "wacced out murals", "album": "GNX"}],
        "vlc-xspf-2026-11-28",
    )
    manager, started = stub_manager

    resp = client.post(
        "/api/library/add", json={"items": [_manifest_row()], "force": True}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["accepted"] == 1
    assert body["job_id"] is not None
    assert body["skipped"] == []
    assert len(started) == 1
    assert [track.title for track in manager.get(body["job_id"]).config.tracks] == [
        "wacced out murals"
    ]


def test_owned_endpoint_and_health_reflect_the_manifest(client, manifest_state):
    from engine import owned

    owned.merge(
        [
            {"artist": "Kendrick Lamar", "title": "wacced out murals"},
            {"artist": "Kendrick Lamar", "title": "squabble up"},
        ],
        "vlc-xspf-2026-11-28",
    )

    body = client.get("/api/owned").json()
    assert body["count"] == 2
    assert body["sources"] == ["vlc-xspf-2026-11-28"]
    assert body["updated_at"] is not None
    assert Path(body["path"]).name == "owned.json"

    assert client.get("/api/health").json()["owned"] == 2
