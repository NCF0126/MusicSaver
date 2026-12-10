"""Perceptually constrained audio-quality matrix.

MusicSaver only exposes quality options a listener can actually hear on car and
headphone playback. Every selectable format is lossy, stereo, 16-bit, at most
48 kHz and capped at 256 kbps (MP3/AAC) or 192 kbps (WMA); anything above those
ceilings is documented in :func:`options_payload` under ``hidden`` with a plain
reason instead of being offered as a choice.

This module is the single source of truth for the matrix: the ffmpeg codec,
container extension, tag format, bitrate tiers, sample rates and perceptual
ceilings live here, and :func:`build_preset` turns a selection into a car-safe
:class:`engine.presets.Preset`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from .presets import Preset


class QualityError(ValueError):
    """Raised when a requested quality option violates the perceptual policy."""


# ---------------------------------------------------------------------------
# Global ceilings. There is deliberately no bit-depth selector: 16-bit already
# exceeds the noise floor and dynamic range of car/headphone playback.
# ---------------------------------------------------------------------------
MAX_SAMPLE_RATE = 48000   # Hz; 44.1 kHz is offered too, but never above 48 kHz
MAX_BIT_DEPTH = 16        # bits; fixed, not selectable
MAX_CHANNELS = 2          # stereo only; mono loses the image, surround is downmixed


@dataclass(frozen=True)
class CodecOption:
    """One offered, lossy, stereo codec with its perceptually justified tiers."""

    id: str
    label: str
    extension: str
    ffmpeg_codec: str
    tag_format: str
    bitrates: Tuple[int, ...]          # kbps, ascending; last entry is the ceiling
    sample_rates: Tuple[int, ...]      # Hz, ascending
    recommended_bitrate_kbps: int
    note: str
    extra_ffmpeg_args: Tuple[str, ...] = ()

    @property
    def ceiling_kbps(self) -> int:
        """Highest bitrate tier this codec may ever offer."""
        return max(self.bitrates)


# Offered matrix, in display order: the formats a car USB head unit can play.
CODECS: Tuple[CodecOption, ...] = (
    CodecOption(
        id="mp3",
        label="MP3",
        extension="mp3",
        ffmpeg_codec="libmp3lame",
        tag_format="id3",
        bitrates=(128, 192, 256),
        sample_rates=(44100, 48000),
        recommended_bitrate_kbps=256,
        note=(
            "Plays on virtually every car USB head unit. 256 kbps is the highest "
            "MP3 tier that stays audibly transparent on this equipment."
        ),
    ),
    CodecOption(
        id="aac",
        label="AAC (M4A)",
        extension="m4a",
        ffmpeg_codec="aac",
        tag_format="mp4",
        bitrates=(128, 192, 256),
        sample_rates=(44100, 48000),
        recommended_bitrate_kbps=256,
        note=(
            "Reaches the same transparency as MP3 in smaller files; only pick it "
            "if the head unit lists M4A/AAC support."
        ),
        extra_ffmpeg_args=("-movflags", "+faststart"),
    ),
    CodecOption(
        id="wma",
        label="WMA 2 (legacy)",
        extension="wma",
        ffmpeg_codec="wmav2",
        tag_format="asf",
        bitrates=(128, 192),
        sample_rates=(44100,),
        recommended_bitrate_kbps=192,
        note=(
            "Legacy Windows Media Audio for older units. It tops out at 192 kbps "
            "and 44.1 kHz, where it is already transparent for car playback."
        ),
    ),
)

_CODECS_BY_ID: Dict[str, CodecOption] = {codec.id: codec for codec in CODECS}

# Lossless containers/bit-depth/rate choices are recognised only to explain why
# they are never offered, not to accept them.
_LOSSLESS_IDS = frozenset({"flac", "alac", "wav", "aiff", "aif", "dsd", "ape", "wv"})

DEFAULT_CODEC_ID = "mp3"
DEFAULT_BITRATE_KBPS = 256
DEFAULT_SAMPLE_RATE = 44100

#: Human-readable reasons for every quality knob that is deliberately absent.
HIDDEN_OPTIONS: Tuple[Dict[str, str], ...] = (
    {
        "option": "MP3 320 kbps",
        "reason": (
            "320 kbps MP3 sounds identical to 256 kbps in blind listening tests and "
            "only makes files about 25% larger."
        ),
    },
    {
        "option": "FLAC (lossless)",
        "reason": (
            "Lossless files are several times larger with no audible benefit; "
            "256 kbps MP3/AAC is already transparent in a car or on headphones."
        ),
    },
    {
        "option": "WAV (uncompressed)",
        "reason": (
            "Uncompressed PCM is ~10x the size of the same song at 256 kbps MP3 "
            "and sounds no different after conversion."
        ),
    },
    {
        "option": "ALAC (lossless)",
        "reason": (
            "Apple lossless is as bulky as FLAC and inaudible versus 256 kbps AAC; "
            "the head unit does not need it either."
        ),
    },
    {
        "option": "24-bit depth",
        "reason": (
            "16-bit already exceeds the dynamic range of car and headphone playback; "
            "24-bit would only add file size."
        ),
    },
    {
        "option": "88.2-192 kHz sample rates",
        "reason": (
            "Anything above 48 kHz is ultrasonic: it cannot be heard and is "
            "downsampled on playback, so it costs space for nothing."
        ),
    },
    {
        "option": "More than 2 channels (5.1/surround)",
        "reason": (
            "Every car head unit and headphone set downmixes to stereo, so extra "
            "channels are discarded; stereo is what is offered."
        ),
    },
    {
        "option": "Mono (1 channel)",
        "reason": (
            "Mono collapses the stereo image; stereo is always preserved because "
            "it costs nothing extra at these bitrates."
        ),
    },
)


def _approx_mb_per_min(bitrate_kbps: Optional[int]) -> Optional[float]:
    """Roughly how many megabytes one minute of audio occupies at a CBR bitrate."""
    if not bitrate_kbps:
        return None
    return round(float(bitrate_kbps) * 60.0 / 8.0 / 1000.0, 2)


def _require_codec(codec_id: object) -> CodecOption:
    key = codec_id.strip().lower() if isinstance(codec_id, str) else ""
    codec = _CODECS_BY_ID.get(key)
    if codec is not None:
        return codec
    if key in _LOSSLESS_IDS:
        raise QualityError(
            f"Lossless '{key}' is not offered: it is several times larger and "
            "audibly identical to 256 kbps MP3/AAC on car and headphone playback."
        )
    raise QualityError(
        f"Unknown codec {codec_id!r}; offered codecs are {sorted(_CODECS_BY_ID)}."
    )


def _require_bitrate(codec: CodecOption, bitrate_kbps: object) -> int:
    kbps = _coerce_whole_number(bitrate_kbps, "Bitrate", unit="kbps")
    if kbps in codec.bitrates:
        return kbps
    if kbps > codec.ceiling_kbps:
        raise QualityError(
            f"{kbps} kbps is above the {codec.label} ceiling of "
            f"{codec.ceiling_kbps} kbps: higher bitrates are not audibly better "
            "for this codec, they only make files larger."
        )
    raise QualityError(
        f"{kbps} kbps is not an offered {codec.label} tier; choose one of "
        f"{list(codec.bitrates)}."
    )


def _require_sample_rate(codec: CodecOption, sample_rate: object) -> int:
    hz = _coerce_whole_number(sample_rate, "Sample rate", unit="Hz")
    if hz in codec.sample_rates:
        return hz
    if hz > MAX_SAMPLE_RATE:
        raise QualityError(
            f"{hz} Hz is above the {MAX_SAMPLE_RATE} Hz ceiling: sample rates "
            "above 48 kHz are inaudible and only add file size."
        )
    raise QualityError(
        f"{hz} Hz is not offered for {codec.label}; supported: "
        f"{list(codec.sample_rates)}."
    )


def _coerce_whole_number(value: object, what: str, unit: str = "") -> int:
    """Coerce an int (or ``"256"`` / ``"256k"`` string) and reject fractions."""
    suffix = f" {unit}" if unit else ""
    if isinstance(value, bool):
        raise QualityError(f"{what} must be a whole number{suffix}, got {value!r}.")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise QualityError(f"{what} must be a whole number{suffix}, got {value!r}.")
        return int(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text.endswith("k"):
            text = text[:-1]
        try:
            number = float(text)
        except ValueError:
            raise QualityError(
                f"{what} must be a whole number{suffix}, got {value!r}."
            ) from None
        if not number.is_integer():
            raise QualityError(f"{what} must be a whole number{suffix}, got {value!r}.")
        return int(number)
    raise QualityError(f"{what} must be a whole number{suffix}, got {value!r}.")


def _require_channels(channels: object) -> int:
    count = _coerce_whole_number(channels, "Channels")
    if count != MAX_CHANNELS:
        raise QualityError(
            f"Only stereo ({MAX_CHANNELS} channels) is offered; got {count} "
            "channel(s). Mono loses the stereo image and surround is downmixed "
            "by every car head unit."
        )
    return count


def build_preset(
    codec_id: str,
    bitrate_kbps: int,
    sample_rate: int,
    channels: int = MAX_CHANNELS,
) -> "Preset":
    """Validate a user selection and return a car-safe :class:`Preset`.

    Raises :class:`QualityError` for anything the perceptual policy hides: MP3
    above 256 kbps, WMA above 192 kbps, lossless/hi-res formats, sample rates
    above 48 kHz, and mono or surround channel counts.
    """
    # Imported lazily: engine.presets imports this module at import time, so a
    # module-level import here would create a cycle.
    from .presets import Preset

    codec = _require_codec(codec_id)
    kbps = _require_bitrate(codec, bitrate_kbps)
    hz = _require_sample_rate(codec, sample_rate)
    _require_channels(channels)

    return Preset(
        id=f"custom-{codec.id}-{kbps}-{hz}",
        name=f"{codec.label} {kbps} kbps / {hz / 1000:g} kHz (car-safe)",
        extension=codec.extension,
        codec=codec.ffmpeg_codec,
        bitrate=f"{kbps}k",
        sample_rate=hz,
        channels=MAX_CHANNELS,
        tag_format=codec.tag_format,
        folder_template="{artist}/{album}",
        filename_template="{track_number:02d} - {title}",
        max_files_warn=700,
        extra_ffmpeg_args=list(codec.extra_ffmpeg_args),
    )


def _parse_bitrate_kbps(value: Optional[str]) -> Optional[int]:
    """Parse a preset bitrate such as ``256k`` into an integer kbps value."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text.endswith("k"):
        text = text[:-1]
    try:
        return int(float(text))
    except ValueError:
        return None


def _codec_for_preset(preset: "Preset") -> Optional[CodecOption]:
    for codec in CODECS:
        if codec.ffmpeg_codec == preset.codec and codec.extension == preset.extension:
            return codec
    return None


def spec_from_preset(preset: "Preset") -> dict:
    """Summarise a preset as a flat quality spec (used by jobs/UI output)."""
    kbps = _parse_bitrate_kbps(preset.bitrate)
    codec = _codec_for_preset(preset)
    return {
        "codec": preset.codec,
        "label": codec.label if codec is not None else preset.name,
        "extension": preset.extension,
        "bitrate": preset.bitrate,
        "bitrate_kbps": kbps,
        "sample_rate": preset.sample_rate,
        "channels": preset.channels,
        "tag_format": preset.tag_format,
        "approx_mb_per_min": _approx_mb_per_min(kbps),
    }


def options_payload() -> dict:
    """Return the complete quality chooser payload for the web UI.

    ``codecs`` holds only perceptually justified choices; ``hidden`` explains
    every option that is intentionally absent so the UI can show *why* instead
    of offering a size-only or inaudible setting.
    """
    codecs: List[dict] = []
    for codec in CODECS:
        recommended = codec.recommended_bitrate_kbps
        codecs.append(
            {
                "id": codec.id,
                "label": codec.label,
                "extension": codec.extension,
                "ffmpeg_codec": codec.ffmpeg_codec,
                "tag_format": codec.tag_format,
                "bitrates": [
                    {
                        "kbps": kbps,
                        "label": (
                            f"{kbps} kbps (recommended)"
                            if kbps == recommended
                            else f"{kbps} kbps"
                        ),
                    }
                    for kbps in codec.bitrates
                ],
                "sample_rates": list(codec.sample_rates),
                "channels": MAX_CHANNELS,
                "recommended_bitrate_kbps": recommended,
                "approx_mb_per_min": _approx_mb_per_min(recommended),
                "note": codec.note,
            }
        )

    return {
        "default": {
            "codec": DEFAULT_CODEC_ID,
            "bitrate_kbps": DEFAULT_BITRATE_KBPS,
            "sample_rate": DEFAULT_SAMPLE_RATE,
        },
        "codecs": codecs,
        "sample_rates": [
            {
                "hz": 44100,
                "label": "44.1 kHz",
                "note": "CD rate; the safest choice for older head units.",
            },
            {
                "hz": 48000,
                "label": "48 kHz",
                "note": (
                    "Native rate of most digital sources; no audible gain above "
                    "44.1 kHz on this equipment."
                ),
            },
        ],
        "policy": {
            "max_sample_rate_hz": MAX_SAMPLE_RATE,
            "max_bit_depth": MAX_BIT_DEPTH,
            "max_channels": MAX_CHANNELS,
            "statement": (
                "Every offered option is lossy, 16-bit, stereo and capped at "
                "48 kHz, 256 kbps for MP3/AAC and 192 kbps for WMA. Listening "
                "tests show no audible benefit above these ceilings, so higher "
                "settings would only increase file size."
            ),
        },
        "hidden": [dict(item) for item in HIDDEN_OPTIONS],
    }
