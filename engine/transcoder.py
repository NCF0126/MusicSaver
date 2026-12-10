"""ffmpeg-based transcoding to a target preset."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from .presets import Preset

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

# file extension -> ffmpeg muxer format
_CONTAINER_FORMATS = {
    "mp3": "mp3",
    "m4a": "mp4",
    "mp4": "mp4",
    "wma": "asf",
    "asf": "asf",
    "flac": "flac",
    "wav": "wav",
    "ogg": "ogg",
    "opus": "opus",
}


class TranscodeError(RuntimeError):
    pass


def check_ffmpeg() -> None:
    for binary in (FFMPEG, FFPROBE):
        if shutil.which(binary) is None and not Path(binary).is_file():
            raise TranscodeError(f"Required binary not found: {binary}")


def probe(path: str | Path) -> dict:
    """Return a small dict of ffprobe facts about a file."""
    cmd = [
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (subprocess.SubprocessError, OSError) as exc:
        raise TranscodeError(f"ffprobe failed on {path}: {exc}") from exc
    if out.returncode != 0:
        raise TranscodeError(f"ffprobe error on {path}: {out.stderr.strip()[:300]}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as exc:
        raise TranscodeError(f"ffprobe returned invalid JSON for {path}") from exc


def _container_format(extension: str) -> str:
    return _CONTAINER_FORMATS.get(extension.lower(), extension.lower())


_HAS_SOXR: Optional[bool] = None


def _has_soxr() -> bool:
    global _HAS_SOXR
    if _HAS_SOXR is None:
        try:
            proc = subprocess.run(
                [FFMPEG, "-hide_banner", "-buildconf"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            _HAS_SOXR = "soxr" in proc.stdout.lower()
        except (OSError, subprocess.SubprocessError):
            _HAS_SOXR = False
    return bool(_HAS_SOXR)


def _resample_args(sample_rate: int) -> list:
    """High-precision SoXR resampler when available, plain -ar otherwise."""
    if _has_soxr():
        return ["-af", f"aresample=resampler=soxr:osr={sample_rate}:precision=28"]
    return ["-ar", str(sample_rate)]


def _bitrate_bps(value: Optional[str]) -> int:
    """Parse a preset bitrate such as ``320k`` into bits per second."""
    if not value:
        return 0
    text = str(value).strip().lower()
    try:
        if text.endswith("k"):
            return int(float(text[:-1]) * 1000)
        return int(float(text))
    except ValueError:
        return 0


def _matches_preset(info: dict, preset: Preset) -> bool:
    """True when the probed audio already satisfies the preset's target spec."""
    streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        return False
    stream = streams[0]
    if preset.codec == "libmp3lame":
        codec_ok = stream.get("codec_name") == "mp3"
    else:
        codec_ok = stream.get("codec_name") == preset.codec
    if not codec_ok:
        return False
    try:
        sample_rate = int(stream.get("sample_rate") or 0)
        channels = int(stream.get("channels") or 0)
    except (TypeError, ValueError):
        return False
    if sample_rate != preset.sample_rate or channels != preset.channels:
        return False
    target = _bitrate_bps(preset.bitrate)
    if target:
        # Prefer the audio stream's bitrate: some containers (ASF/WMA) report a
        # much larger format-level bitrate because it includes muxing overhead.
        raw = stream.get("bit_rate") or info.get("format", {}).get("bit_rate")
        try:
            actual = int(float(raw or 0))
        except (TypeError, ValueError):
            actual = 0
        if actual and abs(actual - target) > target * 0.05:
            return False
    return True


def strip_xing_header(src: str | Path, dst: str | Path | None = None) -> Path:
    """Losslessly remux an MP3 so it has no Xing/Info header (audio is copied).

    Some head units read the Xing/Info frame as VBR metadata and refuse the file;
    remuxing drops that frame without touching the audio frames.
    """
    src_p = Path(src)
    dst_p = Path(dst) if dst else src_p
    tmp = dst_p.with_name(f".repack-{dst_p.name}")
    cmd = [
        FFMPEG, "-hide_banner", "-nostdin", "-y",
        "-i", str(src_p),
        "-map", "0:a:0",
        "-c:a", "copy",
        "-write_xing", "0",
        "-id3v2_version", "3",
        "-write_id3v1", "0",
        "-map_metadata", "0",
        "-f", "mp3",
        str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
        if proc.returncode != 0:
            raise TranscodeError(
                f"repack failed for {src_p.name}: "
                f"{proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else 'unknown error'}"
            )
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise TranscodeError(f"repack produced no output for {src_p.name}")
        os.replace(tmp, dst_p)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return dst_p


def transcode(src: str | Path, dst: str | Path, preset: Preset, copy_if_matching: bool = True) -> str:
    """Transcode `src` into `dst` using `preset`. Returns the codec actually used."""
    check_ffmpeg()
    src_p, dst_p = Path(src), Path(dst)
    if not src_p.is_file():
        raise TranscodeError(f"Source does not exist: {src_p}")
    if src_p.resolve() == dst_p.resolve():
        raise TranscodeError("Source and destination are the same file")

    dst_p.parent.mkdir(parents=True, exist_ok=True)
    ext = preset.extension.lower()

    # Pass through only when the source already satisfies the *full* target spec
    # (codec, sample rate, channels, bitrate). A matching extension alone is not
    # enough: a 128 kbps / 48 kHz MP3 must still become 320 kbps / 44.1 kHz.
    pass_through = False
    if copy_if_matching and src_p.suffix.lower() == f".{ext}":
        try:
            pass_through = _matches_preset(probe(src_p), preset)
        except TranscodeError:
            pass_through = False

    fd, tmp_path = tempfile.mkstemp(prefix=".ms-tmp-", dir=str(dst_p.parent))
    os.close(fd)
    tmp = Path(tmp_path)
    try:
        cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-y",
            "-i", str(src_p),
            "-map", "0:a:0",
            "-vn", "-sn", "-dn",
            "-map_metadata", "-1",
        ]
        if pass_through:
            cmd += ["-c:a", "copy"]
            used_codec = "copy"
        else:
            cmd += ["-c:a", preset.codec]
            if preset.bitrate:
                cmd += ["-b:a", preset.bitrate]
            cmd += _resample_args(preset.sample_rate) + ["-ac", str(preset.channels)]
            if preset.codec == "libmp3lame":
                # No Xing/Info header: several Honda/Acura head units treat it as
                # a VBR marker and refuse the file as "unplayable".
                cmd += ["-id3v2_version", "3", "-write_id3v1", "0", "-write_xing", "0"]
            cmd += list(preset.extra_ffmpeg_args)
            used_codec = preset.codec
        cmd += ["-f", _container_format(ext), str(tmp)]

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0:
            raise TranscodeError(
                f"ffmpeg failed ({proc.returncode}) for {src_p.name}: "
                f"{proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else 'unknown error'}"
            )
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise TranscodeError(f"ffmpeg produced no output for {src_p.name}")

        # Validate the result actually contains audio and matches the preset.
        info = probe(tmp)
        streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        if not streams:
            raise TranscodeError(f"Transcoded file has no audio stream: {dst_p.name}")
        if not _matches_preset(info, preset):
            raise TranscodeError(
                f"transcoded file does not match preset '{preset.id}' "
                f"(need {preset.codec} {preset.bitrate or 'lossless'} "
                f"{preset.sample_rate} Hz {preset.channels} ch): {dst_p.name}"
            )

        os.replace(tmp, dst_p)
        return used_codec
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
