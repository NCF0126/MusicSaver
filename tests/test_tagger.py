from mutagen.id3 import ID3

from engine.presets import Preset, get_preset
from engine.tagger import read_explicit, read_tags, tag_file
from engine.transcoder import transcode


def _make_mp3(wav_file, tmp_path):
    dst = tmp_path / "song.mp3"
    transcode(wav_file, dst, get_preset("acura-tsx-2011"))
    return dst


def test_mp3_id3v23_and_id3v1(wav_file, tmp_path):
    dst = _make_mp3(wav_file, tmp_path)
    tag_file(
        dst,
        title="Hello (Official Video)",
        artist="Me",
        album="Alb",
        track_number=7,
        year="2024",
        tag_format="id3",
    )

    tags = ID3(str(dst))
    assert str(tags["TIT2"]) == "Hello"
    assert str(tags["TPE1"]) == "Me"
    assert str(tags["TALB"]) == "Alb"
    assert str(tags["TRCK"]) == "7"
    assert (tags.version[0], tags.version[1]) == (2, 3), "must be ID3v2.3"

    # ID3v1.1 trailer must exist (last 128 bytes start with 'TAG').
    raw = dst.read_bytes()
    assert raw[-128:-125] == b"TAG"


def test_read_tags_roundtrip(wav_file, tmp_path):
    dst = _make_mp3(wav_file, tmp_path)
    tag_file(dst, title="Song", artist="Artist", album="Album", track_number=1, tag_format="id3")
    tags = read_tags(dst)
    assert tags["title"] == "Song"
    assert tags["artist"] == "Artist"
    assert tags["album"] == "Album"


def test_flac_tagging(wav_file, tmp_path):
    from mutagen.flac import FLAC

    dst = tmp_path / "song.flac"
    transcode(wav_file, dst, get_preset("flac"))
    tag_file(dst, title="F", artist="A", album="B", track_number=2, tag_format="flac")
    audio = FLAC(str(dst))
    assert audio["title"] == ["F"]
    assert audio["artist"] == ["A"]


# ---------------------------------------------------------------------------
# Explicit advisory.  Players show the "E" badge from these tags, and the 2011
# TSX library had none of them even for explicit catalogue releases.  Each
# supported tag format must round-trip through read_explicit().
# ---------------------------------------------------------------------------


def _assert_advisory(dst, tag_format):
    tag_file(dst, title="T", artist="A", album="B", tag_format=tag_format, explicit=True)
    assert read_explicit(dst) is True, tag_format

    # A clean release is written as explicitly clean (never reads as explicit).
    tag_file(dst, title="T", artist="A", album="B", tag_format=tag_format, explicit=False)
    assert read_explicit(dst) is False, tag_format

    # Re-tagging without a rating clears the stale advisory: unrated, not clean.
    tag_file(dst, title="T", artist="A", album="B", tag_format=tag_format, explicit=None)
    assert read_explicit(dst) is None, tag_format


def test_explicit_advisory_id3(wav_file, tmp_path):
    dst = _make_mp3(wav_file, tmp_path)
    _assert_advisory(dst, "id3")


def test_explicit_advisory_asf(wav_file, tmp_path):
    dst = tmp_path / "song.wma"
    transcode(wav_file, dst, get_preset("wma-192"))
    _assert_advisory(dst, "asf")


def test_explicit_advisory_flac(wav_file, tmp_path):
    dst = tmp_path / "song.flac"
    transcode(wav_file, dst, get_preset("flac"))
    _assert_advisory(dst, "flac")


def test_explicit_advisory_mp4(wav_file, tmp_path):
    dst = tmp_path / "song.m4a"
    # Bitrate left open: some ffmpeg builds' native AAC encoder lands just
    # outside the preset's 5% bitrate window, which is irrelevant to tagging.
    preset = Preset(
        id="test-m4a",
        name="test m4a",
        extension="m4a",
        codec="aac",
        bitrate=None,
        sample_rate=44100,
        channels=2,
        tag_format="mp4",
        extra_ffmpeg_args=["-movflags", "+faststart"],
    )
    transcode(wav_file, dst, preset)
    _assert_advisory(dst, "mp4")
