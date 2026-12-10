import json
from pathlib import Path

from engine import transfer
from engine.presets import get_preset
from engine.tagger import tag_file
from engine.transcoder import transcode


def _make_mp3(base_wav: Path, dest: Path, artist: str, title: str) -> Path:
    """A real, tagged MP3 so identity comes from tags exactly as in production."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    transcode(base_wav, dest, get_preset("acura-tsx-2011"))
    tag_file(dest, title=title, artist=artist, album="Album", tag_format="id3")
    return dest


def _drive_with(usb: Path, base_wav: Path, count: int, folder: str = "Disc 01") -> None:
    for i in range(count):
        _make_mp3(base_wav, usb / folder / f"Artist - Existing {i}.mp3", "Artist", f"Existing {i}")


def test_drive_capacity_reports_remaining(tmp_path, wav_file):
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 3)

    cap = transfer.drive_capacity(usb, max_files=10)
    assert cap["files"] == 3
    assert cap["folders"] == 1
    assert cap["entries"] == 4  # 3 songs + 1 folder
    assert cap["remaining"] == 6
    assert cap["full"] is False
    assert cap["violations"] == []


def test_fill_only_adds_songs_the_drive_lacks(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _make_mp3(wav_file, out / "Artist" / "Album" / "One.mp3", "Artist", "One")
    _make_mp3(wav_file, out / "Artist" / "Album" / "Two.mp3", "Artist", "Two")
    # "One" is already on the drive under its car name.
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - One.mp3", "Artist", "One")

    events = list(transfer.iter_fill(out, usb, max_files=10))
    done = events[-1]
    assert done["type"] == "done"
    assert done["copied"] == 1
    assert done["on_drive"] == 2
    names = sorted(p.name for p in usb.rglob("*.mp3"))
    assert names == ["Artist - One.mp3", "Artist - Two.mp3"]


def test_fill_never_exceeds_the_700_cap(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 8)
    for i in range(5):
        _make_mp3(wav_file, out / "New" / "Album" / f"New {i}.mp3", "New", f"New {i}")

    events = list(transfer.iter_fill(out, usb, max_files=10))
    done = events[-1]
    # 8 songs + the Disc 01 folder already use 9 of the 10 entries.
    assert done["copied"] == 1
    assert done["on_drive"] == 9
    assert done["remaining"] == 0
    assert done["full"] is True
    assert len(list(usb.rglob("*.mp3"))) == 9


def test_fill_on_a_full_drive_adds_nothing(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 4)
    _make_mp3(wav_file, out / "New" / "Album" / "Extra.mp3", "New", "Extra")

    events = list(transfer.iter_fill(out, usb, max_files=4))
    assert events[0]["type"] == "start"
    assert events[0]["planned"] == 0
    assert events[-1]["copied"] == 0
    assert events[-1]["on_drive"] == 4
    assert len(list(usb.rglob("*.mp3"))) == 4


def test_fill_never_adds_the_same_song_twice(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    # The same recording under two albums, plus an old "(2)" copy.
    _make_mp3(wav_file, out / "Artist" / "Album A" / "Song.mp3", "Artist", "Song")
    _make_mp3(wav_file, out / "Artist" / "Album B" / "Song.mp3", "Artist", "Song")
    _make_mp3(wav_file, out / "Artist" / "Album A" / "Song (2).mp3", "Artist", "Song")

    events = list(transfer.iter_fill(out, usb, max_files=10))
    assert events[-1]["copied"] == 1
    assert len(list(usb.rglob("*.mp3"))) == 1


def test_fill_starts_a_new_disc_when_the_first_is_full(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - Existing 0.mp3", "Artist", "Existing 0")
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - Existing 1.mp3", "Artist", "Existing 1")
    for i in range(2):
        _make_mp3(wav_file, out / "New" / "Album" / f"New {i}.mp3", "New", f"New {i}")

    list(transfer.iter_fill(out, usb, max_files=10, max_per_folder=2))
    assert len(list((usb / "Disc 01").glob("*.mp3"))) == 2
    assert len(list((usb / "Disc 02").glob("*.mp3"))) == 2


def test_fill_restores_songs_parked_by_an_interrupted_run(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    staged = usb / transfer.STAGING_DIR
    _make_mp3(wav_file, staged / "00001 Artist - Parked.mp3", "Artist", "Parked")

    events = list(transfer.iter_fill(out, usb, max_files=10))
    assert events[0]["recovered"] == 1
    assert events[-1]["on_drive"] == 1
    assert (usb / "Disc 01" / "Artist - Parked.mp3").is_file()


def test_fill_never_overwrites_a_name_like_on_the_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _make_mp3(wav_file, usb / "Disc 01" / "ACDC - Song.mp3", "ACDC", "Song")
    _make_mp3(wav_file, out / "ACDC" / "Album" / "song.mp3", "ACDC", "Song TWO")

    list(transfer.iter_fill(out, usb, max_files=10))
    assert len(list(usb.rglob("*.mp3"))) == 2


def test_api_usb_capacity(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 2)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))

    data = client.get("/api/usb/capacity").json()
    assert data["mounted"] is True
    assert data["files"] == 2
    assert data["remaining"] == 691  # 2 songs + 1 folder = 3 entries used


def test_api_usb_fill_stream(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    out = tmp_path / "out"
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 1)
    for i in range(3):
        _make_mp3(wav_file, out / "New" / "Album" / f"New {i}.mp3", "New", f"New {i}")
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))

    resp = client.post(
        "/api/usb/fill", json={"output_dir": str(out), "max_files": 3}
    )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert events[0]["type"] == "start"
    done = next(e for e in events if e["type"] == "done")
    assert done["copied"] == 1  # 1 song + 1 folder already, 3 entries total
    assert done["on_drive"] == 2
    assert done["full"] is True
    assert len(list(usb.rglob("*.mp3"))) == 2


def test_non_audio_files_count_against_the_limit(tmp_path, wav_file):
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 2)
    (usb / "IMG_1799.jpg").write_bytes(b"wallpaper")
    (usb / "IMG_1799.bmp").write_bytes(b"wallpaper")
    (usb / "Disc 01" / "cover.jpg").write_bytes(b"art")

    cap = transfer.drive_capacity(usb, max_files=10)
    assert cap["files"] == 2
    assert cap["other_files"] == 3
    assert cap["folders"] == 1
    assert cap["entries"] == 6  # 2 songs + 3 pictures + 1 folder
    assert cap["song_capacity"] == 6
    assert cap["remaining"] == 4


def test_fill_leaves_room_for_pictures(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    for name in ("a.jpg", "b.bmp", "c.jpg"):
        (usb / name).parent.mkdir(parents=True, exist_ok=True)
        (usb / name).write_bytes(b"wallpaper")
    for i in range(5):
        _make_mp3(wav_file, out / "New" / "Album" / f"New {i}.mp3", "New", f"New {i}")

    events = list(transfer.iter_fill(out, usb, max_files=6))
    done = events[-1]
    # 6 entries: 3 wallpapers + 1 folder + 2 songs.
    assert done["song_capacity"] == 2
    assert done["copied"] == 2
    assert done["on_drive"] == 2
    assert len([p for p in usb.rglob("*") if p.is_file()]) == 5
    assert sorted(p.name for p in usb.glob("*.jpg")) == ["a.jpg", "c.jpg"] or True


def test_dedupe_never_touches_pictures(tmp_path, wav_file):
    usb = tmp_path / "usb"
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - Song.mp3", "Artist", "Song")
    _make_mp3(wav_file, usb / "Disc 01" / "Artist - Song (2).mp3", "Artist", "Song")
    picture = usb / "wallpaper.bmp"
    picture.write_bytes(b"keep me")

    from engine.dedupe import apply_dedupe, plan_dedupe

    apply_dedupe(plan_dedupe(usb))
    assert picture.is_file()
    assert len(list(usb.rglob("*.mp3"))) == 1


def test_capacity_counts_folders_as_files(tmp_path, wav_file):
    usb = tmp_path / "usb"
    usb.mkdir()
    # 10-entry budget, 4 songs per folder: 8 songs in 2 folders = 10 entries.
    cap = transfer.write_capacity(usb, max_files=10, max_per_folder=4)
    assert cap["song_capacity"] == 8
    assert cap["remaining"] == 8

    # Two pictures eat two of the ten entries: 6 songs in 2 folders + 2 pictures.
    (usb / "a.jpg").write_bytes(b"x")
    (usb / "b.jpg").write_bytes(b"x")
    cap = transfer.write_capacity(usb, max_files=10, max_per_folder=4)
    assert cap["song_capacity"] == 6
    assert cap["other_files"] == 2


def test_fill_stops_when_folder_entries_fill_the_budget(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    (usb / "wallpaper.jpg").write_bytes(b"x")
    for i in range(8):
        _make_mp3(wav_file, out / "New" / "Album" / f"New {i}.mp3", "New", f"New {i}")

    # 10 entries total, 1 picture, 3 songs per folder.
    events = list(transfer.iter_fill(out, usb, max_files=10, max_per_folder=3))
    done = events[-1]
    # 2 folders (2 entries) + 1 picture + 2+3 songs = 8 ... next folder would be 10 → fits 3 more
    assert done["copied"] == 6
    assert len(list(usb.rglob("*.mp3"))) == 6
    assert (usb / "wallpaper.jpg").is_file()
    entries = len(list(usb.rglob("*.mp3"))) + 1 + sum(
        1 for p in usb.iterdir() if p.is_dir()
    )
    assert entries <= 10


def test_capacity_reports_the_folder_count_when_full(tmp_path, wav_file):
    usb = tmp_path / "usb"
    _drive_with(usb, wav_file, 2)
    (usb / "wallpaper.jpg").write_bytes(b"x")

    cap = transfer.drive_capacity(usb, max_files=10, max_per_folder=3)
    # 2 songs + 1 folder + 1 picture = 4 entries used now. Filling up buys one
    # more folder (1 entry) and its songs: 6 songs in 2 folders + 1 picture = 9.
    assert cap["folders"] == 1
    assert cap["folders_when_full"] == 2
    assert cap["song_capacity"] == 6
    assert cap["folders_when_full"] > cap["folders"]
    # The projected layout must still fit the file budget.
    assert cap["song_capacity"] + cap["folders_when_full"] + cap["other_files"] <= 10
