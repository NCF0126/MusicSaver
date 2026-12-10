from pathlib import Path

import pytest

from engine.presets import get_preset
from engine.transcoder import TranscodeError, probe, transcode


def test_wav_to_mp3(wav_file, tmp_path):
    preset = get_preset("acura-tsx-2011")
    dst = tmp_path / "out.mp3"
    codec = transcode(wav_file, dst, preset)
    assert codec == "libmp3lame"
    assert dst.is_file() and dst.stat().st_size > 0
    info = probe(dst)
    assert info["format"]["format_name"] == "mp3"
    assert any(s.get("codec_type") == "audio" for s in info["streams"])


def test_pass_through_when_extension_matches(wav_file, tmp_path):
    # Transcode once to mp3, then again mp3 -> mp3 with the same preset.
    preset = get_preset("acura-tsx-2011")
    first = tmp_path / "first.mp3"
    transcode(wav_file, first, preset)
    second = tmp_path / "second.mp3"
    codec = transcode(first, second, preset)
    assert codec == "copy"


def test_source_and_dest_same_rejected(wav_file):
    from engine.presets import get_preset

    with pytest.raises(TranscodeError):
        transcode(wav_file, wav_file, get_preset("acura-tsx-2011"))


def test_missing_source_rejected(tmp_path):
    with pytest.raises(TranscodeError):
        transcode(tmp_path / "nope.wav", tmp_path / "x.mp3", get_preset("acura-tsx-2011"))


def test_mp3_has_no_xing_or_info_header(wav_file, tmp_path):
    preset = get_preset("acura-tsx-2011")
    dst = tmp_path / "out.mp3"
    transcode(wav_file, dst, preset)
    head = dst.read_bytes()[:20000]
    assert b"Xing" not in head
    assert b"Info" not in head


def test_safe_preset_encodes_192k(wav_file, tmp_path):
    preset = get_preset("acura-tsx-2011-safe")
    assert preset.bitrate == "192k"
    dst = tmp_path / "safe.mp3"
    transcode(wav_file, dst, preset)
    info = probe(dst)
    assert int(info["format"]["bit_rate"]) <= 200_000


def test_low_bitrate_mp3_is_reencoded_to_target(wav_file, tmp_path):
    """A 128 kbps / 48 kHz MP3 source must be re-encoded, not copied through."""
    import shutil
    import subprocess

    preset = get_preset("acura-tsx-2011")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    src = tmp_path / "low.mp3"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(wav_file),
            "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "48000",
            str(src),
        ],
        check=True,
        capture_output=True,
    )
    dst = tmp_path / "out.mp3"
    codec = transcode(src, dst, preset)
    assert codec == "libmp3lame"  # re-encoded, not a pass-through copy
    info = probe(dst)
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(audio["sample_rate"]) == 44100
    assert int(audio["channels"]) == 2
    # 256 kbps CBR: the perceptual ceiling from engine/audio_quality.py.
    assert int(float(info["format"]["bit_rate"])) >= 250_000
    assert int(float(audio["bit_rate"])) == 256_000
