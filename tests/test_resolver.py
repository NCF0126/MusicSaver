import shutil
from pathlib import Path

from engine.models import Track
from engine.resolver import LocalLibrary, Resolver


def test_local_match_fuzzy(wav_file, tmp_path):
    shutil.copy(wav_file, tmp_path / "Kendrick Lamar - A.D.H.D (Official Video).wav")
    lib = LocalLibrary(tmp_path, threshold=0.5)
    hit = lib.best_match(Track(title="A.D.H.D", artist="Kendrick Lamar"))
    assert hit is not None
    assert "A.D.H.D" in Path(hit.path).name
    assert hit.provenance == "local"


def test_no_match_below_threshold(wav_file, tmp_path):
    shutil.copy(wav_file, tmp_path / "Completely Different Song.wav")
    lib = LocalLibrary(tmp_path, threshold=0.95)
    assert lib.best_match(Track(title="A.D.H.D", artist="Kendrick Lamar")) is None


def test_resolver_disabled_download_returns_none(tmp_path):
    resolver = Resolver(source_dir=tmp_path, enable_download=False)
    assert resolver.resolve(Track(title="X", artist="Y")) is None


# -- catalogue truth: duration gate, explicit gate, ResolvedFile metadata ------

import engine.download as download_module
import engine.resolver as resolver_module
from engine.enrich import TrackMetadata


class _FakeLookup:
    """Stand-in for engine.enrich.MetadataLookup with canned catalogue data."""

    def __init__(self, metadata):
        self.metadata = metadata
        self.calls = []

    def lookup_track(self, track):
        self.calls.append(track)
        return self.metadata


def _catalogue(**overrides):
    values = {
        "title": "A.D.H.D",
        "album": "good kid, m.A.A.d city",
        "artist": "Kendrick Lamar",
        "explicit": False,
        "duration": 215.0,
    }
    values.update(overrides)
    return TrackMetadata(**values)


def test_local_file_with_wrong_duration_is_rejected_as_a_video_rip(wav_file, tmp_path):
    # The fixture WAV is ~1 s; the catalogue song is 215 s. That is exactly the
    # "5174 s Alive" / "long music-video intro" failure at local-library level.
    shutil.copy(wav_file, tmp_path / "Kendrick Lamar - A.D.H.D.wav")
    resolver = Resolver(
        source_dir=tmp_path,
        enable_download=False,
        lookup=_FakeLookup(_catalogue(duration=215.0)),
    )
    assert resolver.resolve(Track(title="A.D.H.D", artist="Kendrick Lamar")) is None


def test_local_file_with_matching_duration_is_accepted_and_populates_catalogue(
    wav_file, tmp_path
):
    shutil.copy(wav_file, tmp_path / "Kendrick Lamar - A.D.H.D.wav")
    resolver = Resolver(
        source_dir=tmp_path,
        enable_download=False,
        lookup=_FakeLookup(_catalogue(explicit=True, duration=1.0)),
    )
    hit = resolver.resolve(Track(title="A.D.H.D", artist="Kendrick Lamar"))
    assert hit is not None
    assert hit.provenance == "local"
    assert hit.source_kind == "local"
    assert hit.catalogue_title == "A.D.H.D"
    assert hit.catalogue_album == "good kid, m.A.A.d city"
    assert hit.catalogue_artist == "Kendrick Lamar"
    assert hit.catalogue_duration == 1.0
    assert hit.explicit is True


def test_clean_looking_local_file_cannot_satisfy_an_explicit_release(wav_file, tmp_path):
    shutil.copy(wav_file, tmp_path / "Kendrick Lamar - A.D.H.D (Clean).wav")
    resolver = Resolver(
        source_dir=tmp_path,
        enable_download=False,
        lookup=_FakeLookup(_catalogue(explicit=True, duration=1.0)),
    )
    assert resolver.resolve(Track(title="A.D.H.D", artist="Kendrick Lamar")) is None


def test_no_catalogue_match_keeps_current_local_behaviour(wav_file, tmp_path):
    shutil.copy(wav_file, tmp_path / "Kendrick Lamar - A.D.H.D (Official Video).wav")
    resolver = Resolver(
        source_dir=tmp_path,
        threshold=0.5,
        enable_download=False,
        lookup=_FakeLookup(None),
    )
    hit = resolver.resolve(Track(title="A.D.H.D", artist="Kendrick Lamar"))
    assert hit is not None
    assert hit.source_kind == "local"
    assert hit.catalogue_title == ""
    assert hit.explicit is None


def test_video_rip_local_prefers_a_download(tmp_path, monkeypatch):
    fake_audio = tmp_path / "download.m4a"
    fake_audio.write_bytes(b"fake-audio")
    calls = {}

    def fake_download_info(
        track,
        dest_dir,
        timeout=600,
        rotator=None,
        cookies=None,
        catalogue=None,
        allow_user_uploads=False,
    ):
        calls["catalogue"] = catalogue
        return {
            "path": fake_audio,
            "candidate": {},
            "confidence": 1.0,
            "source_quality": 0.5,
            "source_kind": "official_audio",
        }

    monkeypatch.setattr(resolver_module, "download_track_info", fake_download_info)
    resolver = Resolver(
        source_dir=tmp_path / "empty-library",
        enable_download=True,
        staging_dir=tmp_path / "staging",
        lookup=_FakeLookup(_catalogue(explicit=True, duration=215.0)),
    )
    hit = resolver.resolve(Track(title="A.D.H.D", artist="Kendrick Lamar"))
    assert hit is not None
    assert hit.provenance == "download"
    assert hit.source_kind == "official_audio"
    assert hit.catalogue_title == "A.D.H.D"
    assert hit.catalogue_album == "good kid, m.A.A.d city"
    assert hit.catalogue_artist == "Kendrick Lamar"
    assert hit.catalogue_duration == 215.0
    assert hit.explicit is True
    assert calls["catalogue"] is not None


def test_resolver_returns_unresolved_when_only_a_clean_download_exists(tmp_path, monkeypatch):
    track = Track(title="Gin and Juice", artist="Snoop Dogg")
    catalogue = TrackMetadata(
        title="Gin and Juice",
        album="Doggystyle",
        artist="Snoop Dogg",
        explicit=True,
        duration=210.0,
    )
    clean = {
        "id": "clean",
        "title": "Snoop Dogg - Gin and Juice (Clean)",
        "uploader": "Snoop Dogg - Topic",
        "artist": "Snoop Dogg",
        "duration": 210,
        "music": True,
        "url": "https://music.youtube.com/watch?v=clean",
    }
    monkeypatch.setattr(download_module, "search_candidates", lambda *a, **k: [clean])
    resolver = Resolver(
        source_dir=tmp_path / "empty-library",
        enable_download=True,
        staging_dir=tmp_path / "staging",
        lookup=_FakeLookup(catalogue),
    )
    assert resolver.resolve(track) is None


def test_resolver_uses_explicit_download_for_explicit_catalogue_release(tmp_path, monkeypatch):
    track = Track(title="Gin and Juice", artist="Snoop Dogg")
    catalogue = TrackMetadata(
        title="Gin and Juice",
        album="Doggystyle",
        artist="Snoop Dogg",
        explicit=True,
        duration=210.0,
    )
    clean = {
        "id": "clean",
        "title": "Snoop Dogg - Gin and Juice (Clean)",
        "uploader": "Snoop Dogg - Topic",
        "artist": "Snoop Dogg",
        "duration": 210,
        "music": True,
        "url": "https://music.youtube.com/watch?v=clean",
    }
    dirty = {
        "id": "dirty",
        "title": "Snoop Dogg - Gin and Juice (Explicit)",
        "uploader": "Snoop Dogg - Topic",
        "artist": "Snoop Dogg",
        "duration": 211,
        "music": True,
        "url": "https://music.youtube.com/watch?v=dirty",
    }
    output = tmp_path / "dirty.m4a"
    output.write_bytes(b"fake-audio")

    monkeypatch.setattr(
        download_module, "search_candidates", lambda *a, **k: [dict(clean), dict(dirty)]
    )
    monkeypatch.setattr(
        download_module,
        "_download_candidate",
        lambda cand, dest_dir, timeout, client, cookies=None: output,
    )
    resolver = Resolver(
        source_dir=tmp_path / "empty-library",
        enable_download=True,
        staging_dir=tmp_path / "staging",
        lookup=_FakeLookup(catalogue),
    )
    hit = resolver.resolve(track)
    assert hit is not None
    assert hit.provenance == "download"
    assert hit.explicit is True
