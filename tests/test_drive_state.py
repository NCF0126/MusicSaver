import json
from pathlib import Path

from engine.drive_state import DriveMemory, drive_key
from engine.presets import get_preset
from engine.tagger import tag_file
from engine.transcoder import transcode
from engine import transfer


def _make_mp3(base_wav: Path, dest: Path, artist: str, title: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    transcode(base_wav, dest, get_preset("acura-tsx-2011"))
    tag_file(dest, title=title, artist=artist, album="Album", tag_format="id3")
    return dest


def _library(root: Path, base_wav: Path, count: int) -> None:
    for i in range(count):
        _make_mp3(base_wav, root / "Artist" / "Album" / f"Song {i}.mp3", "Artist", f"Song {i}")


def _events(text: str) -> list:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# --------------------------------------------------------------------- memory


def test_memory_survives_a_restart(tmp_path):
    path = tmp_path / "drives.json"
    first = DriveMemory(path)
    first.merge_songs("uuid:AAAA-BBBB", {"a|song": "A - Song.mp3"})
    first.save()

    second = DriveMemory(path)  # simulates the app starting again
    record = second.get("uuid:AAAA-BBBB")
    assert record is not None
    assert record.songs == {"a|song": "A - Song.mp3"}


def test_preference_is_persisted(tmp_path):
    path = tmp_path / "drives.json"
    memory = DriveMemory(path)
    assert memory.remember_previous is True  # on by default

    memory.set_remember_previous(False)
    assert DriveMemory(path).remember_previous is False

    memory.set_remember_previous(True)
    assert DriveMemory(path).remember_previous is True


def test_damaged_state_file_is_quarantined(tmp_path):
    path = tmp_path / "drives.json"
    path.write_text("{not json", encoding="utf-8")

    memory = DriveMemory(path)
    assert memory.drives == {}
    assert memory.remember_previous is True
    assert not path.exists()
    assert list(tmp_path.glob("drives.json.bad-*"))


def test_keys_on_other_drives_excludes_the_current_one(tmp_path):
    memory = DriveMemory(tmp_path / "drives.json")
    memory.merge_songs("drive-a", {"x|one": "one.mp3"})
    memory.merge_songs("drive-b", {"y|two": "two.mp3"})

    assert memory.keys_on_other_drives("drive-b") == {"x|one"}
    assert memory.keys_on_other_drives(None) == {"x|one", "y|two"}


def test_drive_key_prefers_the_volume_uuid():
    drive = {
        "device": "/dev/sdz",
        "size_bytes": 100,
        "serial": "SERIAL1",
        "partitions": [{"uuid": "1234-ABCD", "label": "ACURA_TSX"}],
    }
    assert drive_key(drive) == "uuid:1234-ABCD"
    assert drive_key({"partitions": [{"label": "ACURA_TSX"}], "serial": "S1", "size_bytes": 1}) == (
        "label:ACURA_TSX|serial:S1"
    )
    assert drive_key(None, "/media/john/ACURA_TSX") == "path:/media/john/ACURA_TSX"


# ----------------------------------------------------------------------- fill


def test_plan_fill_skips_songs_delivered_to_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    _library(out, wav_file, 3)
    usb = tmp_path / "usb"

    keys = {transfer.file_identity(p)[0] for p in out.rglob("*.mp3")}
    already_given = {sorted(keys)[0]}

    plan = transfer.plan_fill(out, usb, max_files=10, exclude_keys=already_given)
    assert len(plan) == 2
    assert not (already_given & {item.key for item in plan})


def test_iter_fill_reports_how_many_were_skipped(tmp_path, wav_file):
    out = tmp_path / "out"
    _library(out, wav_file, 3)
    usb = tmp_path / "usb"
    keys = {transfer.file_identity(p)[0] for p in out.rglob("*.mp3")}

    events = list(transfer.iter_fill(out, usb, max_files=10, exclude_keys=keys))
    assert events[0]["skipped_elsewhere"] == 3
    assert events[0]["planned"] == 0
    assert events[-1]["copied"] == 0
    assert len(list(usb.rglob("*.mp3"))) == 0


# ------------------------------------------------------------------------ api


def test_api_drives_list_and_preference(client, monkeypatch, tmp_path):
    import app.main as main

    monkeypatch.setattr(main, "memory", DriveMemory(tmp_path / "state.json"))
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: None)

    data = client.get("/api/drives").json()
    assert data["remember_previous_drives"] is True
    assert data["drives"] == []

    updated = client.post(
        "/api/drives/preference", json={"remember_previous_drives": False}
    ).json()
    assert updated["remember_previous_drives"] is False
    assert main.memory.remember_previous is False


def test_fill_records_the_drive_and_the_next_drive_skips_those_songs(
    client, monkeypatch, tmp_path, wav_file
):
    import app.main as main

    monkeypatch.setattr(main, "memory", DriveMemory(tmp_path / "state.json"))
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)

    out = tmp_path / "out"
    _library(out, wav_file, 3)

    current = {"root": str(tmp_path / "drive1")}
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: current["root"])

    events = _events(client.post("/api/usb/fill", json={"output_dir": str(out)}).text)
    assert next(e for e in events if e["type"] == "done")["copied"] == 3

    # The first drive is now remembered with its three songs.
    drives = client.get("/api/drives").json()["drives"]
    assert len(drives) == 1 and drives[0]["songs"] == 3

    # A second, empty drive: memory on, so those songs must be skipped.
    drive2 = tmp_path / "drive2"
    drive2.mkdir()
    current["root"] = str(drive2)
    events2 = _events(client.post("/api/usb/fill", json={"output_dir": str(out)}).text)
    assert events2[0]["skipped_elsewhere"] == 3
    assert next(e for e in events2 if e["type"] == "done")["copied"] == 0
    assert list(drive2.rglob("*.mp3")) == []

    # Turning the memory off lets the second drive get the same songs.
    client.post("/api/drives/preference", json={"remember_previous_drives": False})
    events3 = _events(client.post("/api/usb/fill", json={"output_dir": str(out)}).text)
    assert next(e for e in events3 if e["type"] == "done")["copied"] == 3
    assert len(list(drive2.rglob("*.mp3"))) == 3


def test_api_drives_forget(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    monkeypatch.setattr(main, "memory", DriveMemory(tmp_path / "state.json"))
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)

    out = tmp_path / "out"
    _library(out, wav_file, 2)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(tmp_path / "drive1"))
    client.post("/api/usb/fill", json={"output_dir": str(out)})

    key = client.get("/api/drives").json()["drives"][0]["key"]
    assert client.delete("/api/drives", params={"key": key}).status_code == 200
    assert client.get("/api/drives").json()["drives"] == []
    assert client.delete("/api/drives", params={"key": key}).status_code == 404


def test_api_rescan_replaces_the_record(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    monkeypatch.setattr(main, "memory", DriveMemory(tmp_path / "state.json"))
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)

    usb = tmp_path / "drive1"
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - Song.mp3", "Artist", "Song")
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))

    result = client.post("/api/drives/rescan", json={}).json()
    assert result["songs"] == 1
    assert len(client.get("/api/drives").json()["drives"]) == 1


def test_song_cap_preference_persists(tmp_path):
    path = tmp_path / "drives.json"
    memory = DriveMemory(path)
    assert memory.max_songs == 700

    assert memory.set_max_songs(692) == 692
    assert DriveMemory(path).max_songs == 692

    # Out-of-range values are clamped to the published maximum.
    assert DriveMemory(path).set_max_songs(5000) == 700


def test_fill_respects_the_lower_song_cap(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    monkeypatch.setattr(main, "memory", DriveMemory(tmp_path / "state.json"))
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)

    out = tmp_path / "out"
    _library(out, wav_file, 5)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(tmp_path / "drive1"))

    client.post("/api/drives/preference", json={"max_songs": 3})
    events = _events(client.post("/api/usb/fill", json={"output_dir": str(out)}).text)
    done = next(e for e in events if e["type"] == "done")
    # A 3-entry budget: the Disc folder itself takes one, leaving room for 2 songs.
    assert done["copied"] == 2
    assert done["remaining"] == 0

    cap = client.get("/api/usb/capacity").json()
    assert cap["limits"]["files"] == 3
    assert cap["full"] is True
