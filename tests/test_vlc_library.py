"""Tests for engine/vlc_library.py: append, idempotence, backup, guards."""

import urllib.parse
import xml.etree.ElementTree as ET

import pytest

from engine import vlc_library

XSPF = """<?xml version="1.0" encoding="UTF-8"?>
<playlist xmlns="http://xspf.org/ns/0/" xmlns:vlc="http://www.videolan.org/vlc/playlist/ns/0/" version="1">
\t<title>Media Library</title>
\t<trackList>
\t\t<track>
\t\t\t<location>file:///music/Artist%20One%20-%20A.mp3</location>
\t\t\t<title>A</title>
\t\t\t<creator>Artist One</creator>
\t\t\t<album>Album One</album>
\t\t\t<duration>120000</duration>
\t\t\t<extension application="http://www.videolan.org/vlc/playlist/0">
\t\t\t\t<vlc:id>0</vlc:id>
\t\t\t</extension>
\t\t</track>
\t</trackList>
\t<extension application="http://www.videolan.org/vlc/playlist/0">
\t\t<vlc:item tid="0"/>
\t</extension>
</playlist>
"""


@pytest.fixture
def vlc_env(tmp_path, monkeypatch):
    """A fixture ml.xspf, a private state dir, and refresh enabled."""
    ml = tmp_path / "ml.xspf"
    ml.write_text(XSPF, encoding="utf-8")
    state = tmp_path / "state"
    music = tmp_path / "music"
    music.mkdir()
    monkeypatch.setenv("MUSICSAVER_VLC_ML", str(ml))
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(state))
    monkeypatch.delenv("MUSICSAVER_VLC_REFRESH", raising=False)
    return ml, state, music


def _locations(path):
    tree = ET.parse(path)
    root = tree.getroot()
    ns = {"x": vlc_library.XSPF_NS}
    return [element.text for element in root.findall(".//x:location", ns)]


def _track_count(path):
    tree = ET.parse(path)
    ns = {"x": vlc_library.XSPF_NS}
    return len(tree.getroot().findall(".//x:track", ns))


def test_refresh_appends_only_new_tracks_and_makes_a_backup(vlc_env):
    ml, state, music = vlc_env
    one = music / "New Artist - First Song.mp3"
    two = music / "New Artist - Second Song.mp3"
    one.write_bytes(b"")
    two.write_bytes(b"")

    result = vlc_library.refresh([str(one), str(two)])

    assert result["updated"] is True
    assert result["added"] == 2
    assert _track_count(ml) == 3

    locations = _locations(ml)
    assert vlc_library._file_uri(one) in locations
    assert vlc_library._file_uri(two) in locations
    # Spaces are percent-encoded, like VLC writes them itself.
    encoded = "file://" + urllib.parse.quote(str(one.absolute()), safe="/")
    assert encoded in locations
    assert " " not in encoded

    backups = sorted(state.glob("vlc_ml_before_*.xspf"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == XSPF
    # No temporary file is left behind by the atomic write.
    assert not list(ml.parent.glob(".*.tmp"))

    # VLC's playlist index (the root extension) also learned the new ids.
    tree = ET.parse(ml)
    root = tree.getroot()
    root_extension = next(
        element
        for element in root.findall(f"{{{vlc_library.XSPF_NS}}}extension")
        if element.get("application") == vlc_library.VLC_APP
    )
    items = root_extension.findall(f"{{{vlc_library.VLC_NS}}}item")
    assert [element.get("tid") for element in items] == ["0", "1", "2"]
    ids = [
        element.text
        for element in root.iter(f"{{{vlc_library.VLC_NS}}}id")
    ]
    assert ids == ["0", "1", "2"]


def test_second_refresh_is_a_no_op(vlc_env):
    ml, state, music = vlc_env
    one = music / "New Artist - First Song.mp3"
    one.write_bytes(b"")

    first = vlc_library.refresh([str(one)])
    assert first["updated"] is True
    assert first["added"] == 1
    backups_after_first = sorted(state.glob("vlc_ml_before_*.xspf"))
    assert len(backups_after_first) == 1

    second = vlc_library.refresh([str(one)])
    assert second["updated"] is False
    assert second["added"] == 0
    assert _track_count(ml) == 2
    # Nothing new was written, so no second backup was made.
    assert len(sorted(state.glob("vlc_ml_before_*.xspf"))) == 1


def test_malformed_library_is_refused_without_touching_the_original(vlc_env):
    ml, state, music = vlc_env
    bad = b"<playlist><this is not xml"
    ml.write_bytes(bad)

    result = vlc_library.refresh([str(music / "x.mp3")])

    assert result["updated"] is False
    assert result["added"] == 0
    assert "parse" in result["reason"].lower()
    assert ml.read_bytes() == bad
    assert not list(state.glob("vlc_ml_before_*.xspf"))


def test_running_vlc_refuses_without_touching_the_library(vlc_env, monkeypatch):
    ml, state, music = vlc_env
    one = music / "New Artist - First Song.mp3"
    one.write_bytes(b"")
    original = ml.read_bytes()

    calls = []

    class _Done:
        returncode = 0

    def fake_pgrep(*args, **kwargs):
        calls.append(args[0])
        return _Done()

    # Monkeypatch pgrep itself (through subprocess.run), not the wrapper.
    monkeypatch.setattr(vlc_library.subprocess, "run", fake_pgrep)

    result = vlc_library.refresh([str(one)])

    assert calls == [["pgrep", "-x", "vlc"]]
    assert result["updated"] is False
    assert result["added"] == 0
    assert "vlc" in result["reason"].lower()
    assert ml.read_bytes() == original
    assert not list(state.glob("vlc_ml_before_*.xspf"))


def test_disabled_and_missing_are_reported(vlc_env, monkeypatch):
    ml, _state, music = vlc_env
    one = music / "New Artist - First Song.mp3"
    one.write_bytes(b"")

    monkeypatch.setenv("MUSICSAVER_VLC_REFRESH", "0")
    disabled = vlc_library.refresh([str(one)])
    assert disabled["updated"] is False
    assert "disabled" in disabled["reason"].lower()

    monkeypatch.delenv("MUSICSAVER_VLC_REFRESH")
    monkeypatch.setenv("MUSICSAVER_VLC_ML", str(ml.parent / "missing.xspf"))
    missing = vlc_library.refresh([str(one)])
    assert missing["updated"] is False
    assert "not found" in missing["reason"].lower()


def test_no_new_files_does_not_rewrite_the_library(vlc_env):
    ml, state, _music = vlc_env
    original = ml.read_bytes()

    result = vlc_library.refresh([])

    assert result["updated"] is False
    assert result["added"] == 0
    assert ml.read_bytes() == original
    assert not list(state.glob("vlc_ml_before_*.xspf"))


def test_job_completion_reports_the_vlc_refresh(client, wav_file, tmp_path, monkeypatch):
    import shutil
    import time

    import app.jobs as jobs

    calls = []

    def fake_refresh(paths):
        calls.append(list(paths))
        return {"updated": True, "added": len(paths), "reason": "test"}

    monkeypatch.setattr(jobs, "refresh_vlc_library", fake_refresh)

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
            "preset": "acura-tsx-2011",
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
    assert status["vlc"] == {"updated": True, "added": 1, "reason": "test"}
    assert calls == [[status["results"][0]["output_path"]]]


def test_job_status_stays_running_until_vlc_is_recorded(
    client, wav_file, tmp_path, monkeypatch
):
    import shutil
    import threading
    import time

    import app.jobs as jobs

    entered = threading.Event()
    release = threading.Event()

    def blocking_refresh(paths):
        entered.set()
        release.wait(5)
        return {"updated": True, "added": len(paths), "reason": "test"}

    monkeypatch.setattr(jobs, "refresh_vlc_library", blocking_refresh)

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")
    resp = client.post(
        "/api/jobs",
        files={
            "csv": (
                "x.csv",
                b"name,artist,album,track number\nSong,Artist,Album,1\n",
                "text/csv",
            )
        },
        data={
            "source_dir": str(lib),
            "output_dir": str(tmp_path / "out"),
            "preset": "acura-tsx-2011",
            "enable_download": "false",
            "transfer_to_usb": "false",
        },
    )
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    assert entered.wait(5), "the job never reached the VLC refresh"
    status = client.get(f"/api/jobs/{job_id}").json()
    assert status["status"] == "running", status
    assert status["vlc"] is None

    release.set()
    for _ in range(150):
        status = client.get(f"/api/jobs/{job_id}").json()
        if status["status"] in ("completed", "failed"):
            break
        time.sleep(0.1)
    assert status["status"] == "completed", status
    assert status["vlc"] == {"updated": True, "added": 1, "reason": "test"}
