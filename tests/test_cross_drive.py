"""Cross-drive dedupe: a song must never land on two USB drives.

The tests use tiny untagged WAV files whose ``Artist - Title.wav`` names give a
stable song key through the filename fallback in :mod:`engine.dedupe`, so no
transcoding is needed to prove the identity/exclusion logic.
"""

import json
import shutil
from pathlib import Path

import pytest

from engine import transfer
from engine.dedupe import file_identity
from engine.drive_state import DriveMemory, drive_key
from scripts import dedupe_usb


def _song(root: Path, base_wav: Path, artist: str, title: str) -> Path:
    """A playable audio file named `Artist - Title.wav` under *root*."""
    dest = root / f"{artist} - {title}.wav"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(base_wav, dest)
    return dest


def _key(path: Path) -> str:
    return file_identity(path)[0]


# ------------------------------------------------------------------ detection


def test_plan_cross_dedup_finds_songs_recorded_on_another_drive(tmp_path, wav_file):
    usb = tmp_path / "usb"
    here_one = _song(usb / "Disc 01", wav_file, "Artist", "Song One")
    here_two = _song(usb / "Disc 01", wav_file, "Artist", "Song Two")
    only_here = _song(usb / "Disc 02", wav_file, "Artist", "Only Here")
    # A second physical copy of Song One on this drive: one song, two files.
    here_one_copy = _song(usb / "Disc 02", wav_file, "Artist", "Song One")
    (usb / "cover.jpg").write_bytes(b"not audio")  # must never be considered

    memory = DriveMemory(tmp_path / "drives.json")
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs(
        "drive-a",
        {
            _key(here_one): "Artist - Song One.wav",
            _key(here_two): "Artist - Song Two.wav",
        },
    )

    owners = memory.songs_on_other_drives("drive-b")
    assert owners == {
        _key(here_one): "Drive A",
        _key(here_two): "Drive A",
    }

    report = transfer.plan_cross_dedup(usb, owners)
    assert report["files"] == 4  # audio only; cover.jpg is not scanned
    assert report["duplicates"] == 3  # both copies of Song One + Song Two
    assert report["groups"] == 2  # two distinct songs own files here
    assert sorted(report["remove"]) == sorted(
        [str(here_one), str(here_one_copy), str(here_two)]
    )
    assert str(only_here) not in report["remove"]
    assert report["owners"] == {"Drive A": 3}


def test_plan_cross_dedup_accepts_plain_keys_and_optional_labels(tmp_path, wav_file):
    usb = tmp_path / "usb"
    usb.mkdir()
    song = _song(usb, wav_file, "Artist", "Song")
    key = _key(song)

    labelled = transfer.plan_cross_dedup(usb, {key}, labels={key: "Drive A"})
    assert labelled["duplicates"] == 1
    assert labelled["owners"] == {"Drive A": 1}

    # Without labels the report still works, attributed to an unknown owner.
    unlabelled = transfer.plan_cross_dedup(usb, {key})
    assert unlabelled["remove"] == [str(song)]
    assert unlabelled["owners"] == {transfer.UNKNOWN_OWNER: 1}


def test_songs_on_other_drives_excludes_the_current_drive(tmp_path):
    memory = DriveMemory(tmp_path / "drives.json")
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {"artist|one": "Artist - One.wav"})
    memory.upsert("drive-b", label="Drive B")
    memory.merge_songs("drive-b", {"artist|two": "Artist - Two.wav"})

    assert memory.songs_on_other_drives("drive-b") == {"artist|one": "Drive A"}
    assert memory.songs_on_other_drives("drive-a") == {"artist|two": "Drive B"}
    assert memory.songs_on_other_drives(None) == {
        "artist|one": "Drive A",
        "artist|two": "Drive B",
    }


# -------------------------------------------------------------------- repack


def test_iter_car_repack_skips_songs_delivered_to_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    songs = [_song(out, wav_file, "Artist", f"Song {n}") for n in range(1, 4)]
    usb = tmp_path / "usb"

    blocked = {_key(songs[0])}
    events = list(transfer.iter_car_repack(out, usb, exclude_keys=blocked))
    done = events[-1]

    assert done["type"] == "done"
    assert done["total"] == 2
    assert done["copied"] == 2
    assert done["excluded"] == 1
    assert done["truncated"] == 0
    names = sorted(p.name for p in usb.rglob("*.wav"))
    assert names == ["Artist - Song 2.wav", "Artist - Song 3.wav"]


def test_iter_car_repack_exclusion_does_not_consume_the_song_cap(tmp_path, wav_file):
    out = tmp_path / "out"
    songs = [_song(out, wav_file, "Artist", f"Song {n}") for n in range(1, 4)]
    usb = tmp_path / "usb"

    # Three songs, one excluded, cap of two: the exclusion must not waste a slot.
    events = list(
        transfer.iter_car_repack(
            out, usb, max_files=2, exclude_keys={_key(songs[0])}
        )
    )
    assert events[-1]["total"] == 2
    assert events[-1]["excluded"] == 1
    assert len(list(usb.rglob("*.wav"))) == 2


def test_plan_car_layout_honours_exclusion(tmp_path, wav_file):
    out = tmp_path / "out"
    songs = [_song(out, wav_file, "Artist", f"Song {n}") for n in range(1, 4)]
    usb = tmp_path / "usb"

    plan = transfer.plan_car_layout(out, usb, exclude_keys={_key(songs[1])})
    planned = [src for src, _ in plan]
    assert planned == [songs[0], songs[2]]


# -------------------------------------------------------------------- mirror


def test_iter_transfer_skips_songs_delivered_to_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    songs = [_song(out / "Album", wav_file, "Artist", f"Song {n}") for n in range(1, 4)]
    usb = tmp_path / "usb"
    usb.mkdir()

    blocked = {_key(songs[1])}
    events = list(transfer.iter_transfer(out, usb, exclude_keys=blocked))
    file_events = [e for e in events if e["type"] == "file"]
    statuses = [e["status"] for e in file_events]

    assert statuses.count("excluded") == 1
    assert statuses.count("copied") == 2
    done = events[-1]
    assert done["copied"] == 2
    assert done["excluded"] == 1
    assert done["skipped_elsewhere"] == 1
    assert not (usb / "Album" / songs[1].name).exists()
    assert (usb / "Album" / songs[0].name).is_file()
    assert (usb / "Album" / songs[2].name).is_file()

    # Releasing the drive (empty exclusion) makes the skipped song deliverable.
    events = list(transfer.iter_transfer(out, usb, exclude_keys=set()))
    assert events[-1]["copied"] == 1
    assert (usb / "Album" / songs[1].name).is_file()


# ------------------------------------------------------- cleared-drive release


def test_clear_drive_releases_its_songs_for_other_drives(tmp_path, wav_file):
    usb = tmp_path / "usb"
    usb.mkdir()
    song = _song(usb, wav_file, "Artist", "Song")

    memory = DriveMemory(tmp_path / "drives.json")
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(song): song.name})
    memory.upsert("drive-b", label="Drive B")

    others = memory.songs_on_other_drives("drive-b")
    assert others == {_key(song): "Drive A"}
    assert transfer.plan_cross_dedup(usb, others)["duplicates"] == 1

    # Clearing Drive A releases its songs: they no longer block Drive B.
    assert memory.clear_drive("drive-a") is True
    assert memory.get("drive-a") is None
    assert memory.keys_on_other_drives("drive-b") == set()
    assert memory.songs_on_other_drives("drive-b") == {}
    assert transfer.plan_cross_dedup(usb, memory.songs_on_other_drives("drive-b")) == {
        "files": 1,
        "duplicates": 0,
        "groups": 0,
        "remove": [],
        "owners": {},
    }

    # The release is persistent (it is a save-backed forget), and idempotent.
    assert DriveMemory(memory.path).keys_on_other_drives("drive-b") == set()
    assert memory.clear_drive("drive-a") is False


def test_clear_drive_unknown_key_returns_false(tmp_path):
    memory = DriveMemory(tmp_path / "drives.json")
    assert memory.clear_drive("uuid:DOES-NOT-EXIST") is False


# ---------------------------------------------------------------------------
# Every write path on drive B must refuse a song recorded on drive A.
#
# The exclusion set is always the one the app derives from the cross-drive
# memory (``DriveMemory.songs_on_other_drives``); the same contract feeds fill,
# a job's DiscWriter and both rebuild layouts.
# ---------------------------------------------------------------------------


def _remember_on_drive_a(tmp_path: Path, songs) -> DriveMemory:
    """A drive memory where Drive A holds *songs* (nothing else is known)."""
    memory = DriveMemory(tmp_path / "drives.json")
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(path): path.name for path in songs})
    return memory


def _excluded_from_drive_b(memory: DriveMemory) -> set:
    return set(memory.songs_on_other_drives("drive-b"))


def test_fill_refuses_a_song_recorded_on_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    blocked = _song(out, wav_file, "Artist", "Song One")
    allowed = _song(out, wav_file, "Artist", "Song Two")
    usb = tmp_path / "usb"
    memory = _remember_on_drive_a(tmp_path, [blocked])

    events = list(
        transfer.iter_fill(
            out, usb, max_files=10, exclude_keys=_excluded_from_drive_b(memory)
        )
    )

    assert events[0]["skipped_elsewhere"] == 1
    assert events[0]["planned"] == 1
    assert events[-1]["copied"] == 1
    assert sorted(p.name for p in usb.rglob("*.wav")) == ["Artist - Song Two.wav"]
    assert not (usb / "Disc 01" / blocked.name).exists()
    assert (usb / "Disc 01" / allowed.name).is_file()


def test_job_disc_writer_refuses_a_song_recorded_on_another_drive(
    wav_file, tmp_path, monkeypatch
):
    """A conversion job's live USB copy must not put Drive A's song on Drive B."""
    import asyncio

    import app.jobs as jobs
    from app.jobs import JobConfig, JobManager
    from engine.dedupe import song_key
    from engine.importer import load_tracks

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    shutil.copy(wav_file, lib / "Artist - Two.wav")
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(
        jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb)
    )

    memory = DriveMemory(tmp_path / "drives.json")
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {song_key("Artist", "One"): "Artist - One.mp3"})

    def exclusion(_root: str) -> set:
        return _excluded_from_drive_b(memory)

    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\n").tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
            usb_exclusion=exclusion,
        )
    )
    asyncio.run(manager._run(job))

    assert job.status == "completed", job.error
    assert [p.name for p in usb.rglob("*.mp3")] == ["Artist - Two.mp3"]
    one = next(r for r in job.results if r.label.endswith("One"))
    two = next(r for r in job.results if r.label.endswith("Two"))
    assert one.usb_path is None  # refused, not copied to Drive B
    assert two.usb_path and Path(two.usb_path).is_file()


def test_car_repack_refuses_a_song_recorded_on_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    blocked = _song(out, wav_file, "Artist", "Song One")
    allowed = _song(out, wav_file, "Artist", "Song Two")
    usb = tmp_path / "usb"
    memory = _remember_on_drive_a(tmp_path, [blocked])

    events = list(
        transfer.iter_car_repack(
            out, usb, exclude_keys=_excluded_from_drive_b(memory)
        )
    )
    done = events[-1]

    assert done["type"] == "done"
    assert done["copied"] == 1
    assert done["excluded"] == 1
    assert done["skipped_elsewhere"] == 1
    assert done["truncated"] == 0
    assert sorted(p.name for p in usb.rglob("*.wav")) == ["Artist - Song Two.wav"]
    assert not (usb / "Disc 01" / blocked.name).exists()
    assert (usb / "Disc 01" / allowed.name).is_file()


def test_mirror_transfer_refuses_a_song_recorded_on_another_drive(tmp_path, wav_file):
    out = tmp_path / "out"
    blocked = _song(out, wav_file, "Artist", "Song One")
    allowed = _song(out, wav_file, "Artist", "Song Two")
    usb = tmp_path / "usb"
    usb.mkdir()
    memory = _remember_on_drive_a(tmp_path, [blocked])

    events = list(
        transfer.iter_transfer(
            out, usb, exclude_keys=_excluded_from_drive_b(memory)
        )
    )
    file_events = [e for e in events if e["type"] == "file"]
    statuses = [e["status"] for e in file_events]

    assert statuses.count("excluded") == 1
    assert statuses.count("copied") == 1
    assert events[-1]["copied"] == 1
    assert events[-1]["excluded"] == 1
    assert events[-1]["skipped_elsewhere"] == 1
    assert not (usb / blocked.name).exists()
    assert (usb / allowed.name).is_file()


# ------------------------------------- releasing a cleared drive, API and engine


def test_clearing_drive_a_releases_its_songs_for_drive_b(tmp_path, wav_file):
    out = tmp_path / "out"
    song = _song(out / "Album", wav_file, "Artist", "Song")
    memory = _remember_on_drive_a(tmp_path, [song])

    blocked = _excluded_from_drive_b(memory)
    assert blocked == {_key(song)}
    assert transfer.plan_fill(out, tmp_path / "usb_before", exclude_keys=blocked) == []

    # The "cleared" release: Drive A no longer owns the song, persistently.
    assert memory.clear_drive("drive-a") is True
    assert memory.get("drive-a") is None
    assert _excluded_from_drive_b(memory) == set()
    assert DriveMemory(memory.path).songs_on_other_drives("drive-b") == {}
    assert memory.clear_drive("drive-a") is False  # idempotent

    released = _excluded_from_drive_b(memory)
    # Every write path can now deliver the released song to Drive B.
    usb_fill = tmp_path / "usb_fill"
    events = list(transfer.iter_fill(out, usb_fill, max_files=10, exclude_keys=released))
    assert events[-1]["copied"] == 1
    assert (usb_fill / "Disc 01" / "Artist - Song.wav").is_file()

    usb_repack = tmp_path / "usb_repack"
    done = list(
        transfer.iter_car_repack(out, usb_repack, exclude_keys=released)
    )[-1]
    assert done["copied"] == 1 and done["excluded"] == 0

    usb_mirror = tmp_path / "usb_mirror"
    usb_mirror.mkdir()
    done = list(transfer.iter_transfer(out, usb_mirror, exclude_keys=released))[-1]
    assert done["copied"] == 1 and done["excluded"] == 0

    usb_job = tmp_path / "usb_job"
    usb_job.mkdir()
    writer = transfer.DiscWriter(usb_job, out, exclude_keys=released)
    assert writer.add(song)[0] == "copied"
    assert [p.name for p in usb_job.rglob("*.wav")] == ["Artist - Song.wav"]


def test_api_deleting_drive_a_releases_its_songs(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    usb = tmp_path / "usb"
    song = _song(usb / "Disc 01", wav_file, "Artist", "Song")
    unique = _song(usb / "Disc 01", wav_file, "Artist", "Only Here")

    memory = DriveMemory(tmp_path / "drives.json")
    monkeypatch.setattr(main, "memory", memory)
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(song): song.name})

    before = client.get("/api/usb/capacity").json()
    assert before["cross_drive_duplicates"] == 1

    response = client.delete("/api/drives", params={"key": "drive-a"})
    assert response.status_code == 200
    assert response.json()["released"] == "drive-a"
    assert client.get("/api/drives").json()["drives"] == []

    after = client.get("/api/usb/capacity").json()
    assert after["cross_drive_duplicates"] == 0
    assert after["cross_drive_groups"] == 0
    assert after["cross_drive_owners"] == []

    # With the release in place the cleanup has nothing to remove and the song stays.
    body = client.post(
        "/api/usb/dedupe",
        json={"root": str(usb), "scope": "all-drives", "apply": True},
    ).json()
    assert body["duplicates"] == 0
    assert body["removed"] == 0
    assert song.is_file() and unique.is_file()


# ------------------------------------------------------------------ API cleanup


def test_api_capacity_reports_cross_drive_duplicates_before_and_after_cleanup(
    client, monkeypatch, tmp_path, wav_file
):
    import app.main as main

    usb = tmp_path / "usb"
    duplicate = _song(usb / "Disc 01", wav_file, "Artist", "Song One")
    unique = _song(usb / "Disc 01", wav_file, "Artist", "Only Here")
    wallpaper = usb / "IMG_1799.jpg"
    wallpaper.write_bytes(b"car wallpaper")

    memory = DriveMemory(tmp_path / "drives.json")
    monkeypatch.setattr(main, "memory", memory)
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(duplicate): duplicate.name})

    before = client.get("/api/usb/capacity").json()
    assert before["mounted"] is True
    assert before["cross_drive_duplicates"] == 1
    assert before["cross_drive_groups"] == 1
    assert before["cross_drive_owners"] == [{"label": "Drive A", "songs": 1}]
    assert before["files"] == 2  # the duplicate and the unique song, no wallpaper

    body = client.post(
        "/api/usb/dedupe",
        json={"root": str(usb), "scope": "all-drives", "apply": True},
    ).json()
    assert body["removed"] == 1

    after = client.get("/api/usb/capacity").json()
    assert after["cross_drive_duplicates"] == 0
    assert after["cross_drive_groups"] == 0
    assert after["cross_drive_owners"] == []
    assert after["files"] == 1
    assert not duplicate.exists()
    assert unique.is_file()
    assert wallpaper.is_file()


def test_api_all_drives_dedupe_removes_only_cross_drive_duplicates(
    client, monkeypatch, tmp_path, wav_file
):
    import app.main as main

    usb = tmp_path / "usb"
    duplicate = _song(usb / "Disc 01", wav_file, "Artist", "Song One")
    duplicate_copy = _song(usb / "Disc 02", wav_file, "Artist", "Song One")
    unique = _song(usb / "Disc 01", wav_file, "Artist", "Only Here")
    wallpaper = usb / "IMG_1799.jpg"
    wallpaper.write_bytes(b"car wallpaper")
    cover = usb / "Disc 01" / "cover.jpg"
    cover.write_bytes(b"album art")

    memory = DriveMemory(tmp_path / "drives.json")
    monkeypatch.setattr(main, "memory", memory)
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(duplicate): duplicate.name})

    response = client.post(
        "/api/usb/dedupe",
        json={"root": str(usb), "scope": "all-drives", "apply": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["scope"] == "all-drives"
    assert body["files"] == 3
    assert body["unique"] == 1
    assert body["duplicates"] == 2  # both physical copies of the same song
    assert body["groups"] == 1
    assert body["removed"] == 2
    assert body["applied"] is True
    assert body["owners"] == [{"label": "Drive A", "songs": 2}]
    assert sorted(body["remove"]) == sorted([str(duplicate), str(duplicate_copy)])

    # Only the cross-drive duplicates are gone: unique songs and non-audio stay.
    assert not duplicate.exists()
    assert not duplicate_copy.exists()
    assert unique.is_file()
    assert wallpaper.is_file()
    assert cover.is_file()
    assert not (usb / "Disc 02").exists() or not any((usb / "Disc 02").iterdir())

    after = client.get("/api/usb/capacity").json()
    assert after["cross_drive_duplicates"] == 0
    assert after["cross_drive_owners"] == []
    assert after["other_files"] == 2  # wallpaper + cover


@pytest.mark.parametrize("layout", ["car", "mirror"])
def test_api_usb_transfer_never_reintroduces_another_drives_songs(
    client, monkeypatch, tmp_path, wav_file, layout
):
    import app.main as main

    out = tmp_path / "out"
    blocked = _song(out, wav_file, "Artist", "Song One")
    allowed = _song(out, wav_file, "Artist", "Song Two")
    usb = tmp_path / "usb"
    usb.mkdir()

    memory = DriveMemory(tmp_path / "drives.json")
    monkeypatch.setattr(main, "memory", memory)
    monkeypatch.setattr(main, "_mounted_drive", lambda root: None)
    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(blocked): blocked.name})

    response = client.post(
        "/api/usb/transfer", json={"output_dir": str(out), "layout": layout}
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    assert events[0]["type"] == "start"
    assert events[0]["skipped_elsewhere"] == 1
    done = next(e for e in events if e["type"] == "done")
    assert done["excluded"] == 1
    assert done["skipped_elsewhere"] == 1
    assert done["copied"] == 1

    names = [p.name for p in usb.rglob("*.wav")]
    assert names == ["Artist - Song Two.wav"]  # the blocked song never landed
    assert blocked.name not in names
    assert allowed.name in names


# ------------------------------------------------- one-off cleanup script path


def test_dedupe_script_fill_refuses_another_drives_song_and_refreshes_record(
    tmp_path, wav_file, monkeypatch, capsys
):
    """scripts/dedupe_usb.py --fill is a write path and must honour the memory."""
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(tmp_path / "state"))

    out = tmp_path / "out"
    blocked = _song(out, wav_file, "Artist", "Song One")
    allowed_two = _song(out, wav_file, "Artist", "Song Two")
    allowed_three = _song(out, wav_file, "Artist", "Song Three")
    usb = tmp_path / "usb-b"
    usb.mkdir()

    memory = DriveMemory()
    memory.upsert("drive-a", label="Drive A")
    memory.merge_songs("drive-a", {_key(blocked): blocked.name})
    assert DriveMemory(memory.path).keys_on_other_drives("drive-b") == {_key(blocked)}

    code = dedupe_usb.main(
        ["--usb", str(usb), "--output", str(out), "--fill", "--apply"]
    )
    assert code == 0
    stdout = capsys.readouterr().out
    assert "skipped elsewhere: 1" in stdout

    # Drive A's song never lands on Drive B; the other songs do.
    on_drive = {_key(path) for path in usb.rglob("*.wav")}
    assert on_drive == {_key(allowed_two), _key(allowed_three)}
    assert _key(blocked) not in on_drive
    assert not any(path.name == blocked.name for path in usb.rglob("*.wav"))

    # --apply refreshed Drive B's record to what is physically on the stick.
    key_b = drive_key(None, str(usb))
    fresh = DriveMemory()
    record = fresh.get(key_b)
    assert record is not None
    assert record.songs == transfer.drive_song_map(usb)
    assert len(record.songs) == 2
    assert _key(blocked) not in record.songs
    assert set(record.songs) == {_key(allowed_two), _key(allowed_three)}


def test_dedupe_script_dry_run_is_read_only_and_apply_repairs_staging(
    tmp_path, wav_file, monkeypatch, capsys
):
    """The preview must never move staged songs or delete stale .part files."""
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(tmp_path / "state"))
    out = tmp_path / "out"
    out.mkdir()

    usb = tmp_path / "usb"
    staging = usb / ".dedupe-staging"
    staging.mkdir(parents=True)
    staged = staging / "00000 Artist - Staged.wav"
    shutil.copyfile(wav_file, staged)
    disc = usb / "Disc 01"
    disc.mkdir()
    part = disc / "Artist - Song.mp3.part"
    part.write_bytes(b"half-written")

    code = dedupe_usb.main(["--usb", str(usb), "--output", str(out), "--fill"])
    assert code == 0
    stdout = capsys.readouterr().out
    assert "dry run — pass --apply to make changes" in stdout

    # Nothing on the device changed: still staged, still half-written.
    assert staged.is_file()
    assert part.is_file()
    assert not (disc / "Artist - Staged.wav").exists()

    # --apply still performs the repairs before rebuilding the drive.
    code = dedupe_usb.main(
        ["--usb", str(usb), "--output", str(out), "--fill", "--apply"]
    )
    assert code == 0
    assert not staging.exists()
    assert not part.exists()
    assert (disc / "Artist - Staged.wav").is_file()
