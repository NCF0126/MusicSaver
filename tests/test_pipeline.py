import shutil
from pathlib import Path

from mutagen.id3 import ID3

from engine.importer import load_tracks
from engine.pipeline import process_track
from engine.presets import get_preset
from engine.resolver import Resolver


def test_end_to_end(wav_file, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")

    csv = "name,artist,album,track number\nSong,Artist,Album,1\n"
    tracks = load_tracks(csv).tracks
    resolver = Resolver(source_dir=lib)
    out = tmp_path / "out"

    result = process_track(tracks[0], resolver, get_preset("acura-tsx-2011"), out)
    assert result.status == "completed", result.error
    f = Path(result.output_path)
    assert f.name == "01 - Song.mp3"
    assert f.is_file() and f.stat().st_size > 0

    tags = ID3(str(f))
    assert str(tags["TIT2"]) == "Song"
    assert str(tags["TPE1"]) == "Artist"
    assert str(tags["TALB"]) == "Album"


def test_unresolved_reports_failed(tmp_path):
    tracks = load_tracks("name,artist\nSong,Artist\n").tracks
    resolver = Resolver(source_dir=tmp_path / "empty")
    result = process_track(tracks[0], resolver, get_preset("acura-tsx-2011"), tmp_path / "out")
    assert result.status == "failed"
    assert "not found" in result.error


def test_wma_preset_end_to_end(wav_file, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    shutil.copy(wav_file, lib / "Artist - Song.wav")
    tracks = load_tracks("name,artist,album,track number\nSong,Artist,Album,2\n").tracks
    result = process_track(
        tracks[0], Resolver(source_dir=lib), get_preset("wma-192"), tmp_path / "out"
    )
    assert result.status == "completed", result.error
    assert result.output_path.endswith(".wma")


# ---------------------------------------------------------------------------
# Catalogue metadata: the CSV row is only a playlist spelling of the song.  The
# resolved file carries the catalogue truth, and it must win for title/album and
# for the explicit advisory (the CSV has no explicit column at all).
# ---------------------------------------------------------------------------


def _resolved(path, **metadata):
    """A real ResolvedFile carrying the catalogue contract fields."""
    from engine.models import ResolvedFile

    return ResolvedFile(
        path=str(path), provenance="download", confidence=1.0, **metadata
    )


class _StubResolver:
    def __init__(self, resolved):
        self._resolved = resolved

    def resolve(self, track):  # noqa: ARG002 - stub
        return self._resolved


def _catalogue_library(tmp_path, wav_file):
    lib = tmp_path / "lib"
    lib.mkdir()
    src = lib / "Nirvana - Come As You Are.wav"
    shutil.copy(wav_file, src)
    return src


def test_catalogue_metadata_wins_and_explicit_advisory_is_readable(wav_file, tmp_path):
    from engine.tagger import read_explicit

    src = _catalogue_library(tmp_path, wav_file)
    tracks = load_tracks(
        "name,artist,album\nCome As You Are (Official Video),Nirvana,Incesticide\n"
    ).tracks
    resolved = _resolved(
        src,
        catalogue_title="Come As You Are",
        catalogue_album="Nevermind",
        catalogue_artist="Nirvana",
        explicit=True,
        catalogue_duration=219.0,
        source_kind="official_audio",
    )

    result = process_track(
        tracks[0], _StubResolver(resolved), get_preset("acura-tsx-2011"), tmp_path / "out"
    )

    assert result.status == "completed", result.error
    assert result.explicit is True
    tags = ID3(result.output_path)
    assert str(tags["TIT2"]) == "Come As You Are"  # catalogue title, not the CSV one
    assert str(tags["TALB"]) == "Nevermind"  # catalogue album, not the CSV one
    assert str(tags["TPE1"]) == "Nirvana"
    # Players show the "E" badge from this advisory; the bug was that it was
    # never written even though the catalogue says explicit.
    assert read_explicit(result.output_path) is True


def test_clean_catalogue_track_gets_no_true_advisory(wav_file, tmp_path):
    from engine.tagger import read_explicit

    src = _catalogue_library(tmp_path, wav_file)
    tracks = load_tracks("name,artist,album\nCome As You Are,Nirvana,Incesticide\n").tracks

    clean = _resolved(
        src,
        catalogue_title="Come As You Are",
        catalogue_album="Nevermind",
        catalogue_artist="Nirvana",
        explicit=False,
    )
    result = process_track(
        tracks[0], _StubResolver(clean), get_preset("acura-tsx-2011"), tmp_path / "clean"
    )
    assert result.status == "completed", result.error
    assert read_explicit(result.output_path) is False  # explicitly clean, never "E"

    # Nothing known about the rating: the file must stay unrated, not "clean".
    unknown = _resolved(src, catalogue_title="Come As You Are", explicit=None)
    result = process_track(
        tracks[0], _StubResolver(unknown), get_preset("acura-tsx-2011"), tmp_path / "unknown"
    )
    assert result.status == "completed", result.error
    assert read_explicit(result.output_path) is None


def test_resolved_metadata_is_read_defensively(wav_file, tmp_path):
    """No catalogue match (empty fields) falls back to the CSV row."""
    src = _catalogue_library(tmp_path, wav_file)
    tracks = load_tracks("name,artist,album\nCome As You Are,Nirvana,Incesticide\n").tracks
    result = process_track(
        tracks[0],
        _StubResolver(_resolved(src)),  # catalogue fields left empty/None
        get_preset("acura-tsx-2011"),
        tmp_path / "out",
    )
    assert result.status == "completed", result.error
    tags = ID3(result.output_path)
    assert str(tags["TIT2"]) == "Come As You Are"
    assert str(tags["TALB"]) == "Incesticide"


def test_rerun_of_the_same_batch_creates_no_new_files(wav_file, tmp_path):
    from engine.pipeline import process_batch

    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("One", "Two", "Three"):
        shutil.copy(wav_file, lib / f"Artist - {name}.wav")

    tracks = load_tracks(
        "name,artist,album\nOne,Artist,A\nTwo,Artist,A\nThree,Artist,A\n"
    ).tracks
    resolver = Resolver(source_dir=lib)
    preset = get_preset("acura-tsx-2011")
    out = tmp_path / "out"

    first = process_batch(tracks, resolver, preset, out)
    assert [r.status for r in first] == ["completed"] * 3
    first_files = sorted(str(p) for p in out.rglob("*.mp3"))
    assert len(first_files) == 3

    # Same batch, same output tree: every row is recognised as a duplicate and
    # the file count is exactly what the first run created.
    second = process_batch(tracks, Resolver(source_dir=lib), preset, out)
    assert [r.status for r in second] == ["duplicate"] * 3
    assert sorted(str(p) for p in out.rglob("*.mp3")) == first_files
    # A duplicate reuses the first run's file rather than encoding a "(2)" copy.
    assert [r.output_path for r in second] == [r.output_path for r in first]


# ---------------------------------------------------------------------------
# Destination tree follows the same catalogue metadata as the tags, and an
# unresolved row reports what really happened instead of blaming the download
# switch.
# ---------------------------------------------------------------------------


def test_catalogue_metadata_builds_the_album_folder_not_unknown_album(wav_file, tmp_path):
    src = _catalogue_library(tmp_path, wav_file)
    # Rebuild-manifest shape: no album, and the playlist's "Official Video" title.
    tracks = load_tracks("name,artist\nCome As You Are (Official Video),Nirvana\n").tracks
    resolved = _resolved(
        src,
        catalogue_title="Come As You Are",
        catalogue_album="Nevermind",
        catalogue_artist="Nirvana",
        explicit=True,
    )
    out = tmp_path / "out"
    result = process_track(tracks[0], _StubResolver(resolved), get_preset("acura-tsx-2011"), out)

    assert result.status == "completed", result.error
    written = Path(result.output_path)
    assert written.relative_to(out).as_posix() == "Nirvana/Nevermind/Come As You Are.mp3"
    # Folder and tag agree, which is what the library-tree audit measures.
    assert str(ID3(written)["TALB"]) == "Nevermind"


def test_no_catalogue_album_falls_back_to_the_csv_album(wav_file, tmp_path):
    src = _catalogue_library(tmp_path, wav_file)
    tracks = load_tracks("name,artist,album\nCome As You Are,Nirvana,Incesticide\n").tracks
    resolved = _resolved(src, catalogue_title="Come As You Are")  # no catalogue album
    out = tmp_path / "out"
    result = process_track(tracks[0], _StubResolver(resolved), get_preset("acura-tsx-2011"), out)

    assert result.status == "completed", result.error
    assert Path(result.output_path).relative_to(out).as_posix() == (
        "Nirvana/Incesticide/Come As You Are.mp3"
    )


def test_empty_album_everywhere_still_lands_in_unknown_album(wav_file, tmp_path):
    src = _catalogue_library(tmp_path, wav_file)
    tracks = load_tracks("name,artist\nCome As You Are,Nirvana\n").tracks
    out = tmp_path / "out"
    result = process_track(
        tracks[0], _StubResolver(_resolved(src)), get_preset("acura-tsx-2011"), out
    )

    assert result.status == "completed", result.error
    assert Path(result.output_path).relative_to(out).as_posix() == (
        "Nirvana/Unknown Album/Come As You Are.mp3"
    )


class _NullResolver:
    """Resolves nothing, like a run where both local and download came up empty."""

    def __init__(self, enable_download: bool):
        self.enable_download = enable_download

    def resolve(self, track):  # noqa: ARG002 - stub
        return None


def test_unresolved_reason_with_downloads_enabled_does_not_claim_they_are_disabled(
    tmp_path,
):
    tracks = load_tracks("name,artist\nSong,Artist\n").tracks
    result = process_track(
        tracks[0], _NullResolver(enable_download=True), get_preset("acura-tsx-2011"), tmp_path / "o"
    )
    assert result.status == "failed"
    assert result.error.startswith("unresolved: ")
    assert "downloads disabled" not in result.error
    assert "no acceptable official/catalogue match" in result.error
    assert "not found" in result.error  # job/report consumers still see this token


def test_unresolved_reason_with_downloads_disabled_says_so(tmp_path):
    tracks = load_tracks("name,artist\nSong,Artist\n").tracks
    result = process_track(
        tracks[0], _NullResolver(enable_download=False), get_preset("acura-tsx-2011"), tmp_path / "o"
    )
    assert result.status == "failed"
    assert "downloads disabled" in result.error


def test_job_failures_list_carries_the_truthful_unresolved_reason(tmp_path, monkeypatch):
    import asyncio

    import app.jobs as jobs
    from app.jobs import JobConfig, JobManager

    monkeypatch.setattr(jobs, "Resolver", lambda **kwargs: _NullResolver(enable_download=True))
    tracks = load_tracks("name,artist\nSong,Artist\n").tracks
    manager = JobManager()
    job = manager.create(
        JobConfig(
            tracks=tracks,
            source_dir=str(tmp_path / "lib"),
            output_dir=str(tmp_path / "out"),
            preset_id="acura-tsx-2011",
            enable_download=True,
            metadata=False,
            transfer_to_usb=False,
        )
    )
    asyncio.run(manager._run(job))

    failures = job.summary()["failures"]
    assert len(failures) == 1
    assert failures[0]["label"] == "Artist - Song"
    assert "no acceptable official/catalogue match" in failures[0]["error"]
    assert "downloads disabled" not in failures[0]["error"]


def test_rerun_with_catalogue_album_adds_no_files(wav_file, tmp_path):
    """The catalogue-based tree must not break the zero-new-files rerun rule."""
    from engine.pipeline import process_batch

    src = _catalogue_library(tmp_path, wav_file)
    resolved = _resolved(
        src,
        catalogue_title="Come As You Are",
        catalogue_album="Nevermind",
        catalogue_artist="Nirvana",
    )
    tracks = load_tracks("name,artist\nCome As You Are (Official Video),Nirvana\n").tracks
    preset = get_preset("acura-tsx-2011")
    out = tmp_path / "out"

    first = process_batch(tracks, _StubResolver(resolved), preset, out)
    assert [r.status for r in first] == ["completed"]
    files = sorted(str(p) for p in out.rglob("*.mp3"))
    assert len(files) == 1
    assert Path(files[0]).relative_to(out).as_posix() == "Nirvana/Nevermind/Come As You Are.mp3"

    second = process_batch(tracks, _StubResolver(resolved), preset, out)
    assert [r.status for r in second] == ["duplicate"]
    assert sorted(str(p) for p in out.rglob("*.mp3")) == files
