"""Target-format presets, including the 2011 Acura TSX USB preset.

Presets can be overridden by a YAML file (`presets.yaml`) that maps preset id to
the same keys. Code defaults always exist, so the app works without the file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .audio_quality import build_preset as _build_quality_preset

try:  # pragma: no cover - yaml is available in this environment
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


@dataclass
class Preset:
    id: str
    name: str
    extension: str          # file extension without the dot, e.g. "mp3"
    codec: str              # ffmpeg audio codec name
    bitrate: Optional[str] = None  # e.g. "320k"; None for lossless
    sample_rate: int = 44100
    channels: int = 2
    tag_format: str = "id3"  # id3 | mp4 | asf | flac | vorbis
    folder_template: str = "{artist}/{album}"
    filename_template: str = "{track_number:02d} - {title}"
    max_files_warn: int = 700
    extra_ffmpeg_args: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "extension": self.extension,
            "codec": self.codec,
            "bitrate": self.bitrate,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "tag_format": self.tag_format,
            "folder_template": self.folder_template,
            "filename_template": self.filename_template,
            "max_files_warn": self.max_files_warn,
            "extra_ffmpeg_args": list(self.extra_ffmpeg_args),
        }


def _car_safe_preset(preset_id: str, name: str, codec_id: str, kbps: int, hz: int) -> Preset:
    """Build a head-unit preset from the perceptual matrix in audio_quality."""
    spec = _build_quality_preset(codec_id, kbps, hz)
    return Preset(
        id=preset_id,
        name=name,
        extension=spec.extension,
        codec=spec.codec,
        bitrate=spec.bitrate,
        sample_rate=spec.sample_rate,
        channels=spec.channels,
        tag_format=spec.tag_format,
        folder_template=spec.folder_template,
        filename_template=spec.filename_template,
        max_files_warn=spec.max_files_warn,
        extra_ffmpeg_args=list(spec.extra_ffmpeg_args),
    )


DEFAULT_PRESETS: Dict[str, Preset] = {
    # Primary target: 2011 Acura TSX (2nd-gen CU2) USB audio. Built from
    # engine.audio_quality so the perceptual ceilings cannot drift apart.
    "acura-tsx-2011": _car_safe_preset(
        "acura-tsx-2011", "2011 Acura TSX (USB, MP3 256)", "mp3", 256, 44100
    ),
    # Conservative fallback for head units that choke on 256 kbps MP3.
    "acura-tsx-2011-safe": _car_safe_preset(
        "acura-tsx-2011-safe", "2011 Acura TSX (USB, MP3 192 — safe)", "mp3", 192, 44100
    ),
    # Legacy CLI presets below intentionally bypass the perceptual ceiling
    # (mp3-320, lossless flac). They are kept for command-line back-compat; the
    # quality chooser never offers them.
    "mp3-320": Preset(
        id="mp3-320", name="MP3 320 kbps", extension="mp3", codec="libmp3lame", bitrate="320k"
    ),    "mp3-256": Preset(
        id="mp3-256", name="MP3 256 kbps", extension="mp3", codec="libmp3lame", bitrate="256k"
    ),
    "mp3-192": Preset(
        id="mp3-192", name="MP3 192 kbps", extension="mp3", codec="libmp3lame", bitrate="192k"
    ),
    "mp3-128": Preset(
        id="mp3-128", name="MP3 128 kbps", extension="mp3", codec="libmp3lame", bitrate="128k"
    ),
    "wma-192": Preset(
        id="wma-192",
        name="WMA 192 kbps (legacy units)",
        extension="wma",
        codec="wmav2",
        bitrate="192k",
        tag_format="asf",
    ),
    "aac-256": Preset(
        id="aac-256",
        name="AAC / M4A 256 kbps",
        extension="m4a",
        codec="aac",
        bitrate="256k",
        tag_format="mp4",
        extra_ffmpeg_args=["-movflags", "+faststart"],
    ),
    "flac": Preset(
        id="flac",
        name="FLAC (lossless archive)",
        extension="flac",
        codec="flac",
        bitrate=None,
        tag_format="flac",
        folder_template="{artist}/{album}",
        filename_template="{track_number:02d} - {title}",
        max_files_warn=10_000,
    ),
}

DEFAULT_PRESET_ID = "acura-tsx-2011"


def _preset_from_dict(data: dict) -> Preset:
    known = {f for f in Preset.__dataclass_fields__}  # type: ignore[attr-defined]
    return Preset(**{k: v for k, v in data.items() if k in known})


def load_presets(yaml_path: Optional[Path] = None) -> Dict[str, Preset]:
    """Return code defaults, optionally overlaid by a presets.yaml file."""
    presets = {pid: Preset(**p.to_dict()) for pid, p in DEFAULT_PRESETS.items()}
    if yaml_path is None:
        yaml_path = Path(__file__).resolve().parent.parent / "presets.yaml"
    if yaml is not None and Path(yaml_path).is_file():
        try:
            data = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8")) or {}
            known = set(Preset.__dataclass_fields__)  # type: ignore[attr-defined]
            for pid, cfg in (data or {}).items():
                if not isinstance(cfg, dict):
                    continue
                base = presets[pid].to_dict() if pid in presets else {"id": pid}
                base.update({k: v for k, v in cfg.items() if k in known})
                if "name" in base and "extension" in base and "codec" in base:
                    presets[pid] = _preset_from_dict(base)
        except Exception:
            # A malformed presets.yaml must never break the app.
            pass
    return presets


_PRESETS = load_presets()


def get_preset(preset_id: str) -> Preset:
    if preset_id not in _PRESETS:
        raise KeyError(f"Unknown preset '{preset_id}'. Known: {sorted(_PRESETS)}")
    return _PRESETS[preset_id]


def list_presets() -> List[dict]:
    return [p.to_dict() for p in _PRESETS.values()]
