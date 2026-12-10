import asyncio
import shutil
from pathlib import Path

from app.jobs import JobConfig, JobManager
from engine.importer import load_tracks


def test_transfer_queue_copies_after_conversion(wav_file, tmp_path, monkeypatch):
    """Conversion and USB copying are decoupled: every finished file is queued and
    a single writer copies them (in order) while the next track keeps converting."""
    import app.jobs as jobs

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    shutil.copy(wav_file, lib / "Artist - Two.wav")
    usb = tmp_path / "usb"
    usb.mkdir()

    monkeypatch.setattr(
        jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb)
    )

    tracks = load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\n").tracks
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
        )
    )

    asyncio.run(manager._run(job))

    assert job.status == "completed", job.error
    completed = [r for r in job.results if r.status == "completed"]
    assert len(completed) == 2
    assert all(r.usb_path for r in completed), [r.usb_error for r in completed]
    assert all(Path(r.usb_path).is_file() for r in completed)
    assert len(list(usb.rglob("*.mp3"))) == 2

    events = []
    while not job.events.empty():
        events.append(job.events.get_nowait())
    transfers = [e for e in events if e["type"] == "transfer"]
    assert len(transfers) == 2
    assert all(e["result"]["usb_path"] for e in transfers)


def test_second_run_skips_existing_output(wav_file, tmp_path):
    """A re-run reuses files already in the output tree instead of duplicating."""
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    out = tmp_path / "out"
    tracks = load_tracks("name,artist,album\nOne,Artist,A\n").tracks

    manager = JobManager()

    def make_job():
        return manager.create(
            JobConfig(
                tracks=tracks,
                source_dir=str(lib),
                output_dir=str(out),
                preset_id="acura-tsx-2011",
                enable_download=False,
                transfer_to_usb=False,
            )
        )

    first = make_job()
    asyncio.run(manager._run(first))
    assert first.results[0].status == "completed"

    second = make_job()
    asyncio.run(manager._run(second))
    assert second.results[0].status == "skipped"
    # no duplicate "(2)" file was created
    assert len(list(out.rglob("*.mp3"))) == 1


def test_job_never_recopies_a_song_already_on_the_drive(wav_file, tmp_path, monkeypatch):
    """A live USB copy must not duplicate what the stick already holds."""
    import asyncio

    import app.jobs as jobs
    from engine.presets import get_preset
    from engine.tagger import tag_file
    from engine.transcoder import transcode

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    shutil.copy(wav_file, lib / "Artist - Two.wav")
    usb = tmp_path / "usb"
    usb.mkdir()
    # The stick already has "One" from an earlier session.
    (usb / "Disc 01").mkdir()
    transcode(wav_file, usb / "Disc 01" / "Artist - One.mp3", get_preset("acura-tsx-2011"))
    tag_file(usb / "Disc 01" / "Artist - One.mp3", title="One", artist="Artist", album="A", tag_format="id3")

    monkeypatch.setattr(jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb))
    tracks = load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\n").tracks
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
        )
    )
    asyncio.run(manager._run(job))

    names = sorted(p.name for p in usb.rglob("*.mp3"))
    assert names == ["Artist - One.mp3", "Artist - Two.mp3"]  # no second copy of One
    one = next(r for r in job.results if r.label.endswith("One"))
    assert one.usb_path and one.usb_path.endswith("Artist - One.mp3")


def test_job_usb_copy_uses_disc_folders_not_artist_trees(wav_file, tmp_path, monkeypatch):
    import asyncio

    import app.jobs as jobs

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb))

    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=load_tracks("name,artist,album\nOne,Artist,A\n").tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
        )
    )
    asyncio.run(manager._run(job))

    folders = [p.name for p in usb.iterdir() if p.is_dir()]
    assert folders == ["Disc 01"]
    assert (usb / "Disc 01" / "Artist - One.mp3").is_file()


def test_job_usb_copy_respects_the_cap_and_wallpapers(wav_file, tmp_path, monkeypatch):
    import asyncio

    import app.jobs as jobs

    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("One", "Two", "Three"):
        shutil.copy(wav_file, lib / f"Artist - {name}.wav")
    usb = tmp_path / "usb"
    usb.mkdir()
    (usb / "wallpaper.bmp").write_bytes(b"car art")
    monkeypatch.setattr(jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb))

    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\nThree,Artist,A\n").tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
            usb_max_songs=3,  # 3 entries: the wallpaper, the Disc folder, one song
        )
    )
    asyncio.run(manager._run(job))

    assert len(list(usb.rglob("*.mp3"))) == 1
    assert (usb / "wallpaper.bmp").is_file()


def test_job_usb_copy_skips_songs_remembered_from_another_drive(wav_file, tmp_path, monkeypatch):
    import asyncio

    import app.jobs as jobs
    from engine.dedupe import song_key

    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    shutil.copy(wav_file, lib / "Artist - Two.wav")
    usb = tmp_path / "usb"
    usb.mkdir()
    monkeypatch.setattr(jobs, "resolve_usb_root", lambda device=None, auto_mount=False: str(usb))

    already_elsewhere = {song_key("Artist", "One")}
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\n").tracks,
            source_dir=str(lib),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=True,
            usb_exclusion=lambda root: already_elsewhere,
        )
    )
    asyncio.run(manager._run(job))

    assert [p.name for p in usb.rglob("*.mp3")] == ["Artist - Two.mp3"]


# ---------------------------------------------------------------------------
# Completeness: one bad row must never abort the run, and every failed or
# unresolved track has to be reported with its reason so the missing songs are
# visible instead of silently absent (795 of 1386 were missing).
# ---------------------------------------------------------------------------


def test_failed_track_is_reported_and_does_not_stop_the_job(wav_file, tmp_path, monkeypatch):
    import csv

    import app.jobs as jobs
    from engine.pipeline import process_track as real_process_track

    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("One", "Broken", "Two"):
        shutil.copy(wav_file, lib / f"Artist - {name}.wav")

    def flaky(track, *args, **kwargs):
        if track.title == "Broken":
            raise RuntimeError("decoder exploded")
        return real_process_track(track, *args, **kwargs)

    monkeypatch.setattr(jobs, "process_track", flaky)

    out = tmp_path / "out"
    tracks = load_tracks(
        "name,artist,album\nOne,Artist,A\nBroken,Artist,A\nTwo,Artist,A\n"
    ).tracks
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(lib),
            output_dir=str(out),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=False,
        )
    )
    asyncio.run(manager._run(job))

    assert job.status == "completed", job.error
    summary = job.summary()
    assert summary["processed"] == 3
    assert summary["completed"] == 2
    assert summary["failed"] == 1
    assert summary["unresolved"] == 1
    assert summary["partial"] is True

    broken = next(r for r in job.results if r.label.endswith("Broken"))
    assert broken.status == "failed"
    assert "decoder exploded" in broken.error
    assert summary["failures"][0]["label"] == "Artist - Broken"
    # The row after the failure was still converted: one track cannot end a job.
    later = next(r for r in job.results if r.label.endswith("Two"))
    assert later.status == "completed" and Path(later.output_path).is_file()
    assert len(list(out.rglob("*.mp3"))) == 2

    # The failure reaches the written report with its reason.
    with (out / "report.csv").open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    row = next(r for r in rows if r["label"] == "Artist - Broken")
    assert row["status"] == "failed" and "decoder exploded" in row["error"]


def test_unresolved_track_is_reported_with_a_reason(wav_file, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")

    tracks = load_tracks("name,artist,album\nOne,Artist,A\nMissing,Artist,A\n").tracks
    out = tmp_path / "out"
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(lib),
            output_dir=str(out),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=False,
        )
    )
    asyncio.run(manager._run(job))

    assert job.status == "completed", job.error
    assert job.summary()["completed"] == 1
    assert job.summary()["unresolved"] == 1
    missing = next(r for r in job.results if r.label.endswith("Missing"))
    assert missing.status == "failed"
    assert "not found" in missing.error
    assert (out / "report.csv").is_file()


def test_rerunning_a_job_adds_no_new_files(wav_file, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("One", "Two"):
        shutil.copy(wav_file, lib / f"Artist - {name}.wav")
    tracks = load_tracks("name,artist,album\nOne,Artist,A\nTwo,Artist,A\n").tracks
    out = tmp_path / "out"

    def run_job():
        manager = JobManager()
        job = manager.create(
            JobConfig(
                tracks=tracks,
                source_dir=str(lib),
                output_dir=str(out),
                preset_id="acura-tsx-2011",
                enable_download=False,
                transfer_to_usb=False,
            )
        )
        asyncio.run(manager._run(job))
        return job

    first = run_job()
    assert [r.status for r in first.results] == ["completed", "completed"]
    first_files = sorted(str(p) for p in out.rglob("*.mp3"))
    assert len(first_files) == 2

    second = run_job()
    assert [r.status for r in second.results] == ["skipped", "skipped"]
    assert sorted(str(p) for p in out.rglob("*.mp3")) == first_files


# ---------------------------------------------------------------------------
# Curation toggle, job level: the flag is authoritative even when a caller
# leaves a blocked_genres list behind. A genre-blocked track must reach
# process_track (i.e. be converted) with curation off, and be dropped with it on.
# ---------------------------------------------------------------------------


class _FakeTrackMetadata:
    def __init__(self, genres, explicit=None):
        self.genres = list(genres)
        self.explicit = explicit


def _fake_genre_lookup(monkeypatch, jobs, genres=("house",)):
    class FakeLookup:
        def __init__(self, enabled=True):  # noqa: ARG002 - mirrors MetadataLookup
            pass

        def lookup_track(self, track):  # noqa: ARG002 - stub
            return _FakeTrackMetadata(genres)

        def flush(self):
            pass

    monkeypatch.setattr(jobs, "MetadataLookup", FakeLookup)


def _record_process_track(monkeypatch, jobs):
    from engine.models import TrackResult

    calls = []

    def fake_process_track(track, *args, **kwargs):  # noqa: ARG001 - stub
        calls.append(track.label())
        return TrackResult(
            row_index=track.row_index, label=track.label(), status="completed"
        )

    monkeypatch.setattr(jobs, "process_track", fake_process_track)
    return calls


def _run_blocked_genre_job(tmp_path, *, apply_curation, blocked_genres):
    tracks = load_tracks("name,artist\nSong,Artist\n").tracks
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(tmp_path / "lib"),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=False,
            transfer_to_usb=False,
            metadata=True,
            apply_curation=apply_curation,
            blocked_genres=blocked_genres,
        )
    )
    asyncio.run(manager._run(job))
    return job


def test_genre_blocked_track_is_dropped_when_curation_is_on(tmp_path, monkeypatch):
    import app.jobs as jobs

    _fake_genre_lookup(monkeypatch, jobs)
    calls = _record_process_track(monkeypatch, jobs)

    job = _run_blocked_genre_job(tmp_path, apply_curation=True, blocked_genres=["house"])

    assert calls == []  # never converted
    assert [r.status for r in job.results] == ["filtered"]
    assert job.results[0].error.startswith("genre: ")
    summary = job.summary()
    assert summary["filtered"] == 1
    assert summary["curation"] == {
        "applied": True,
        "blocked_genres": ["house"],
        "curated_out": 0,
    }


def test_genre_blocked_track_is_converted_when_curation_is_off(tmp_path, monkeypatch):
    import app.jobs as jobs

    _fake_genre_lookup(monkeypatch, jobs)
    calls = _record_process_track(monkeypatch, jobs)

    # The list is still present: the toggle alone must suppress the filter.
    job = _run_blocked_genre_job(tmp_path, apply_curation=False, blocked_genres=["house"])

    assert calls == ["Artist - Song"]  # reached the pipeline instead of being dropped
    assert [r.status for r in job.results] == ["completed"]
    summary = job.summary()
    assert summary["filtered"] == 0
    assert summary["curation"] == {
        "applied": False,
        "blocked_genres": [],
        "curated_out": 0,
    }
