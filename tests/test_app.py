import shutil
import time
from pathlib import Path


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
# Perceptual audio-quality chooser: only audible options are offered, and a
# custom selection reaches the job as a validated preset override.
# ---------------------------------------------------------------------------


def test_audio_options_offer_only_audible_choices(client):
    body = client.get("/api/audio/options").json()
    assert body["default"] == {"codec": "mp3", "bitrate_kbps": 256, "sample_rate": 44100}

    codecs = {codec["id"]: codec for codec in body["codecs"]}
    assert set(codecs) == {"mp3", "aac", "wma"}
    for codec in codecs.values():
        kbps = [tier["kbps"] for tier in codec["bitrates"]]
        assert kbps == sorted(kbps)
        assert 320 not in kbps  # size-only tier is never offered
        assert max(kbps) <= 256
        assert all(hz <= 48000 for hz in codec["sample_rates"])
        assert codec["channels"] == 2
        assert codec["recommended_bitrate_kbps"] in kbps
    # WMA tops out lower: 192 kbps is already transparent on those units.
    assert max(tier["kbps"] for tier in codecs["wma"]["bitrates"]) == 192

    assert {item["hz"] for item in body["sample_rates"]} <= {44100, 48000}
    policy = body["policy"]
    assert policy["max_sample_rate_hz"] == 48000
    assert policy["max_bit_depth"] == 16
    assert policy["max_channels"] == 2
    assert "audible" in policy["statement"]

    hidden = {item["option"] for item in body["hidden"]}
    assert "MP3 320 kbps" in hidden
    assert "FLAC (lossless)" in hidden
    assert "24-bit depth" in hidden
    assert "88.2-192 kHz sample rates" in hidden
    assert all(item["reason"].strip() for item in body["hidden"])


def test_audio_options_expose_one_matrix_per_target(client):
    body = client.get("/api/audio/options").json()
    assert body["default_target"] == "usb"
    targets = {target["id"]: target for target in body["targets"]}
    assert set(targets) == {"usb", "iphone"}
    assert targets["usb"]["best"] == {
        "codec": "mp3",
        "bitrate_kbps": 256,
        "sample_rate": 44100,
    }
    assert targets["iphone"]["best"] == {
        "codec": "aac",
        "bitrate_kbps": 256,
        "sample_rate": 44100,
    }
    assert {codec["id"] for codec in targets["usb"]["codecs"]} == {"mp3", "aac", "wma"}
    assert {codec["id"] for codec in targets["iphone"]["codecs"]} == {"aac", "mp3"}

    iphone = client.get("/api/audio/options?target=iphone").json()
    assert {codec["id"] for codec in iphone["codecs"]} == {"aac", "mp3"}
    assert any(item["option"] == "WMA" for item in iphone["hidden"])

    bad = client.get("/api/audio/options?target=tape-deck")
    assert bad.status_code == 400
    assert "Unknown playback target" in bad.json()["detail"]


def test_job_accepts_an_iphone_target_selection(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {
            "target": "iphone",
            "codec": "aac",
            "bitrate_kbps": "256",
            "sample_rate": "44100",
            "source_dir": "",
            "output_dir": "",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    job = manager.get(body["job_id"])
    assert job.config.preset_override.extension == "m4a"
    assert job.config.audio_spec["target"] == "iphone"
    assert body["audio"]["target"] == "iphone"


def test_job_rejects_a_codec_the_target_cannot_play(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {
            "target": "iphone",
            "codec": "wma",
            "bitrate_kbps": "192",
            "sample_rate": "44100",
        },
    )
    assert resp.status_code == 400, resp.text
    assert "not offered for" in resp.json()["detail"]
    assert started == []
    assert manager.jobs == {}


def test_job_checks_a_named_preset_against_the_supplied_target(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"target": "iphone", "preset": "wma-192"},
    )
    assert resp.status_code == 400, resp.text
    assert "not offered for" in resp.json()["detail"]
    assert started == []
    assert manager.jobs == {}


def test_job_rejects_a_hidden_quality_combo(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"codec": "mp3", "bitrate_kbps": "320", "source_dir": "", "output_dir": ""},
    )
    assert resp.status_code == 400, resp.text
    assert "ceiling" in resp.json()["detail"]
    assert started == []
    assert manager.jobs == {}


def test_job_rejects_a_partial_quality_selection(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"sample_rate": "48000", "source_dir": "", "output_dir": ""},
    )
    assert resp.status_code == 400, resp.text
    assert "codec is required" in resp.json()["detail"]
    assert started == []
    assert manager.jobs == {}


def test_job_uses_the_custom_quality_override(client, monkeypatch):
    resp, manager, started = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {
            "codec": "aac",
            "bitrate_kbps": "192",
            "sample_rate": "48000",
            "source_dir": "",
            "output_dir": "",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    job = manager.get(body["job_id"])
    assert job is not None and started == [job]

    override = job.config.preset_override
    assert override is not None
    assert override.id == "custom-aac-192-48000"
    assert override.extension == "m4a"
    assert override.codec == "aac"
    assert override.bitrate == "192k"
    assert override.sample_rate == 48000

    spec = job.config.audio_spec
    assert spec["codec"] == "aac"
    assert spec["extension"] == "m4a"
    assert spec["bitrate_kbps"] == 192
    assert spec["sample_rate"] == 48000
    assert spec["channels"] == 2
    assert job.config.preset_id == override.id
    assert body["audio"] == spec

    # The status a client polls reports the quality that actually ran.
    status = client.get(f"/api/jobs/{job.id}").json()
    assert status["audio"] == spec
    assert status["preset"] == override.id


def test_job_named_preset_still_carries_its_audio_spec(client, monkeypatch):
    resp, manager, _ = _post_job(
        client,
        monkeypatch,
        b"name,artist\nSong,Artist\n",
        {"source_dir": "", "output_dir": ""},
    )
    assert resp.status_code == 200, resp.text
    job = manager.get(resp.json()["job_id"])
    assert job.config.preset_override is None
    assert job.config.preset_id == "acura-tsx-2011"
    spec = job.config.audio_spec
    assert spec["extension"] == "mp3"
    assert spec["bitrate"] == "256k"
    assert spec["sample_rate"] == 44100
    assert resp.json()["audio"] == spec


# ---------------------------------------------------------------------------
# Local library search + path-safe preview (files already on disk)
# ---------------------------------------------------------------------------


def _make_library(tmp_path, wav_file):
    root = tmp_path / "library"
    root.mkdir()
    shutil.copy(wav_file, root / "Artist - Song.wav")
    return root


def test_library_search_returns_local_rows(client, tmp_path, wav_file):
    root = _make_library(tmp_path, wav_file)
    resp = client.get(
        "/api/library/search", params={"root": str(root), "q": "artist song"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert body["root"] == str(root.resolve())
    row = body["results"][0]
    assert row["artist"] == "Artist"
    assert row["title"] == "Song"
    assert row["id"] == "library:Artist - Song.wav"
    assert row["audio_url"].startswith("/api/library/preview?root=")
    assert "Artist%20-%20Song.wav" in row["audio_url"]
    assert body["limit"] == 50


def test_library_search_blank_query_lists_the_library(client, tmp_path, wav_file):
    root = _make_library(tmp_path, wav_file)
    body = client.get("/api/library/search", params={"root": str(root)}).json()
    assert body["total"] == 1
    assert body["results"][0]["title"] == "Song"


def test_library_search_missing_folder_is_404(client, tmp_path):
    missing = tmp_path / "not-there"
    resp = client.get("/api/library/search", params={"root": str(missing)})
    assert resp.status_code == 404, resp.text
    assert "library folder not found" in resp.json()["detail"]


def test_library_search_clamps_the_limit(client, tmp_path, wav_file):
    root = _make_library(tmp_path, wav_file)
    body = client.get(
        "/api/library/search", params={"root": str(root), "limit": "500"}
    ).json()
    assert body["limit"] == 100  # engine/library.py MAX_LIMIT


def test_library_preview_streams_the_file(client, tmp_path, wav_file):
    root = _make_library(tmp_path, wav_file)
    resp = client.get(
        "/api/library/preview",
        params={"root": str(root), "path": "Artist - Song.wav"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "audio/wav"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.content[:4] == b"RIFF"


def test_library_preview_rejects_a_traversal_path(client, tmp_path, wav_file):
    root = _make_library(tmp_path, wav_file)
    resp = client.get(
        "/api/library/preview",
        params={"root": str(root), "path": "../outside.wav"},
    )
    assert resp.status_code == 400, resp.text
    assert ".." in resp.json()["detail"]


def test_library_preview_missing_file_is_404(client, tmp_path, monkeypatch):
    import app.main as main

    root = tmp_path / "library"
    root.mkdir()
    # Model the race where the resolver accepted a path that is gone by the
    # time the response streams: a 404, not a crash or a 400.
    monkeypatch.setattr(
        main.library, "resolve_audio", lambda _root, _rel: tmp_path / "gone.mp3"
    )
    resp = client.get(
        "/api/library/preview",
        params={"root": str(root), "path": "gone.mp3"},
    )
    assert resp.status_code == 404, resp.text


def test_api_job_end_to_end_with_custom_quality(client, wav_file, tmp_path):
    """A chosen codec really drives the conversion, not just the job config."""
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")
    csv_bytes = b"name,artist,album,track number\nSong,Artist,Album,1\n"

    resp = client.post(
        "/api/jobs",
        files={"csv": ("x.csv", csv_bytes, "text/csv")},
        data={
            "source_dir": str(lib),
            "output_dir": str(tmp_path / "out"),
            "codec": "aac",
            "bitrate_kbps": "128",
            "sample_rate": "44100",
            "enable_download": "false",
            "transfer_to_usb": "false",
        },
    )
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    status = {}
    for _ in range(150):
        status = client.get(f"/api/jobs/{job_id}").json()
        if status["status"] in ("completed", "failed"):
            break
        time.sleep(0.1)

    assert status.get("status") == "completed", status
    assert status["completed"] == 1
    assert status["audio"]["codec"] == "aac"
    assert status["audio"]["extension"] == "m4a"
    assert status["audio"]["bitrate_kbps"] == 128
    out = Path(status["results"][0]["output_path"])
    assert out.is_file()
    assert out.name == "01 - Song.m4a"
