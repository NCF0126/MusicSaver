import shutil
from pathlib import Path

from mutagen.id3 import ID3

from app.jobs import JobConfig, JobManager
from engine.dedupe import (
    apply_dedupe,
    canonical_files,
    duplicate_groups,
    plan_dedupe,
    song_key,
    strip_copy_suffix,
)
from engine.importer import load_tracks
from engine.pipeline import process_track
from engine.presets import get_preset
from engine.resolver import Resolver
from engine import transfer


def test_strip_copy_suffix():
    assert strip_copy_suffix("Song (2)") == "Song"
    assert strip_copy_suffix("Song (12)") == "Song"
    assert strip_copy_suffix("Song (Live)") == "Song (Live)"
    assert strip_copy_suffix("Song") == "Song"


def test_song_key_normalizes_artist_and_title():
    assert song_key("21 Savage", "Bank Account") == song_key("21 savage", "bank account")
    assert song_key("A", "Song (Official Video)") == song_key("A", "Song")
    assert song_key("A", "Song") != song_key("B", "Song")


def _tagged_mp3(src_wav: Path, dest: Path, artist: str, title: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    from engine.tagger import tag_file
    from engine.transcoder import transcode

    transcode(src_wav, dest, get_preset("acura-tsx-2011"))
    tag_file(dest, title=title, artist=artist, album="Album", tag_format="id3")
    return dest


def test_duplicate_groups_keeps_canonical_copy(tmp_path, wav_file):
    root = tmp_path / "tree" / "Artist" / "Album"
    first = _tagged_mp3(wav_file, root / "Song.mp3", "Artist", "Song")
    copy = _tagged_mp3(wav_file, root / "Song (2).mp3", "Artist", "Song")
    other = _tagged_mp3(wav_file, root / "Other.mp3", "Artist", "Other")

    groups = duplicate_groups(tmp_path / "tree")
    assert len(groups) == 1
    assert groups[0].keeper == first
    assert groups[0].extras == [copy]
    assert other in canonical_files(tmp_path / "tree")


def test_duplicate_groups_ignore_different_versions(tmp_path, wav_file):
    root = tmp_path / "tree"
    root.mkdir()
    _tagged_mp3(wav_file, root / "a.mp3", "Artist", "Song")
    # Same tags, but a much longer file must stay: it is a different version.
    import subprocess

    longer_wav = tmp_path / "long.wav"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-ar", "44100", "-ac", "2", str(longer_wav),
        ],
        check=True,
        capture_output=True,
    )
    _tagged_mp3(longer_wav, root / "b.mp3", "Artist", "Song")

    assert duplicate_groups(root) == []


def test_plan_and_apply_dedupe(tmp_path, wav_file):
    root = tmp_path / "tree"
    _tagged_mp3(wav_file, root / "a.mp3", "Artist", "Song")
    _tagged_mp3(wav_file, root / "a (2).mp3", "Artist", "Song")
    _tagged_mp3(wav_file, root / "b.mp3", "Artist", "Other")

    report = plan_dedupe(root)
    assert report.files == 3
    assert report.as_dict()["unique"] == 2
    assert len(report.remove) == 1

    removed = apply_dedupe(report)
    assert removed == 1
    assert not (root / "a (2).mp3").exists()
    assert (root / "a.mp3").exists() and (root / "b.mp3").exists()


def test_pipeline_marks_duplicate_instead_of_encoding_copy(tmp_path, wav_file):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")
    out = tmp_path / "out"

    # Two rows for the same song: the second must reuse the first file.
    tracks = load_tracks(
        "name,artist,album\nSong,Artist,A\nSong (Remastered),Artist,B\n"
    ).tracks
    assert len(tracks) == 2  # the importer keeps these; the pipeline merges them
    resolver = Resolver(source_dir=lib)
    preset = get_preset("acura-tsx-2011")

    from engine.dedupe import SongIndex

    index = SongIndex()
    first = process_track(tracks[0], resolver, preset, out, None, index)
    second = process_track(tracks[1], resolver, preset, out, None, index)

    assert first.status == "completed"
    assert second.status == "duplicate"
    assert second.output_path == first.output_path
    assert len(list(out.rglob("*.mp3"))) == 1


def test_job_dedupes_repeated_songs(tmp_path, wav_file):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - One.wav")
    out = tmp_path / "out"
    tracks = load_tracks(
        "name,artist,album\nOne,Artist,A\nOne (Remastered),Artist,B\n"
    ).tracks

    import asyncio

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

    assert job.summary()["completed"] == 1
    assert job.summary()["duplicates"] == 1
    assert len(list(out.rglob("*.mp3"))) == 1


def test_car_repack_dedupes_and_prunes(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    _tagged_mp3(wav_file, out / "Artist" / "A" / "Song.mp3", "Artist", "Song")
    _tagged_mp3(wav_file, out / "Artist" / "A" / "Song (2).mp3", "Artist", "Song")
    _tagged_mp3(wav_file, out / "Artist" / "B" / "Other.mp3", "Artist", "Other")

    events = list(transfer.iter_car_repack(out, usb, prune=True))
    done = events[-1]
    assert done["type"] == "done"
    assert done["total"] == 2  # one copy per song
    assert done["duplicates"] == 1
    names = sorted(p.name for p in usb.rglob("*.mp3"))
    assert names == ["Artist - Other.mp3", "Artist - Song.mp3"]

    # A stale duplicate left on the drive is pruned.
    stale = usb / "Disc 01" / "Artist - Song (2).mp3"
    stale.write_bytes(b"old")
    events = list(transfer.iter_car_repack(out, usb, prune=True))
    assert events[-1]["pruned"] == 1
    assert not stale.exists()


def test_car_repack_avoids_case_insensitive_collisions(tmp_path, wav_file):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    _tagged_mp3(wav_file, out / "ACDC" / "a" / "Song.mp3", "ACDC", "Song")
    _tagged_mp3(wav_file, out / "ACDC" / "b" / "song.mp3", "ACDC", "Song TWO")

    # Two different songs whose car names only differ by case must both survive.
    events = list(transfer.iter_car_repack(out, usb))
    assert events[-1]["total"] == 2
    assert len(list(usb.rglob("*.mp3"))) == 2


def test_api_usb_dedupe_scans_then_applies(client, monkeypatch, tmp_path, wav_file):
    import app.main as main

    usb = tmp_path / "usb"
    _tagged_mp3(wav_file, usb / "Disc 01" / "Artist - Song.mp3", "Artist", "Song")
    _tagged_mp3(wav_file, usb / "Disc 01" / "Artist - Song (2).mp3", "Artist", "Song")

    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))

    scan = client.post("/api/usb/dedupe", json={}).json()
    assert scan["duplicates"] == 1
    assert scan["unique"] == 1
    assert scan["applied"] is False

    applied = client.post("/api/usb/dedupe", json={"apply": True}).json()
    assert applied["removed"] == 1
    assert len(list(usb.rglob("*.mp3"))) == 1


# ---------------------------------------------------------------------------
# Source/video qualifiers describe *how* a recording was published (the same MP3
# re-uploaded as "Official Video" / "Official Audio" / "Lyric Video" / "[4K]" /
# "Provided to YouTube by ..."), so they must not create a second identity.
# Musical version qualifiers do change the recording and must stay distinct.
# ---------------------------------------------------------------------------


def test_song_key_collapses_source_titles():
    base = song_key("A", "Song")
    variants = [
        "Song (Official Video)",
        "Song (Official Audio)",
        "Song (Official Music Video)",
        "Song (Lyric Video)",
        "Song (Lyrics)",
        "Song (Visualizer)",
        "Song [HD]",
        "Song [4K]",
        "Song (Music Video)",
        "Song (Remastered)",
        "Song - Official Video",
        "Song (2)",
        "Song (2) (2)",
        "Provided to YouTube by Sony Music Entertainment Song",
    ]
    for variant in variants:
        assert song_key("A", variant) == base, variant


def test_song_key_keeps_musical_versions_distinct():
    base = song_key("A", "Song")
    for version in (
        "Song (Remix)",
        "Song (Live)",
        "Song (Acoustic)",
        "Song (Extended Mix)",
        "Song (Dub)",
        "Song (Radio Edit)",
    ):
        assert song_key("A", version) != base, version
        assert song_key("A", version) == song_key("A", version.upper())


def test_duplicate_groups_collapse_source_titles(tmp_path, wav_file):
    root = tmp_path / "tree"
    root.mkdir()
    plain = _tagged_mp3(wav_file, root / "a.mp3", "Artist", "Song")
    video = _tagged_mp3(wav_file, root / "b.mp3", "Artist", "Song (Official Video)")
    audio = _tagged_mp3(wav_file, root / "c.mp3", "Artist", "Song (Official Audio)")
    remix = _tagged_mp3(wav_file, root / "d.mp3", "Artist", "Song (Remix)")

    groups = duplicate_groups(root)
    assert len(groups) == 1
    assert groups[0].keeper == plain
    assert sorted(groups[0].extras) == sorted([video, audio])
    assert remix in canonical_files(root)  # a different recording survives


def test_unmeasurable_file_is_not_deleted_as_a_duplicate(tmp_path, wav_file):
    """A file whose length cannot be read can never be *proven* a duplicate."""
    root = tmp_path / "tree"
    root.mkdir()
    song = _tagged_mp3(wav_file, root / "Song.mp3", "Artist", "Song")
    broken = root / "Song (2).mp3"
    broken.write_bytes(b"old")  # not decodable: no duration

    assert duplicate_groups(root) == []
    assert sorted(canonical_files(root)) == sorted([song, broken])
    report = plan_dedupe(root)
    assert report.remove == []
