"""Perceptually constrained, target-aware audio-quality matrix.

MusicSaver only exposes quality options a listener can actually hear on car and
headphone playback. Every selectable format is lossy, stereo, 16-bit, at most
48 kHz and capped at 256 kbps (MP3/AAC) or 192 kbps (WMA); anything above those
ceilings is documented in :func:`options_payload` under ``hidden`` with a plain
reason instead of being offered as a choice.

The 2011 TSX Tech Package has two genuinely different playback paths:

* ``usb``   - the car's own decoder reads a FAT32 stick (MP3/WMA/AAC).
* ``iphone``- the phone decodes and the car controls it over the USB adapter
  cable; AAC is safer there because the manual's AAC guarantee is iTunes-only
  for the car's decoder.

:func:`options_payload` returns one matrix per target, each with its own
``best`` audible selection.  :func:`build_preset` validates a selection against
the selected target; :func:`validate_preset_for_target` does the same for the
legacy named presets.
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
            "Plays on virtually every car USB head unit. The TSX Tech unit "
            "accepts MP3 up to 320 kbps, but 256 kbps is the highest tier that "
            "stays audibly transparent on this equipment."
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
            "Reaches the same transparency as MP3 in smaller files. On the USB "
            "path the TSX manual only guarantees AAC encoded with iTunes, so MP3 "
            "is the safer USB choice; on the iPhone path the phone decodes AAC "
            "and that caveat does not apply."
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
            "Legacy Windows Media Audio supported by the TSX USB unit. It tops "
            "out at 192 kbps and 44.1 kHz here, where it is already transparent "
            "for car playback."
        ),
    ),
)

_CODECS_BY_ID: Dict[str, CodecOption] = {codec.id: codec for codec in CODECS}


@dataclass(frozen=True)
class Target:
    """One playback path with its own playable codecs and best audible choice.

    ``best`` is deliberately the highest *audible* tier, not the highest number
    the hardware accepts.  The car's USB decoder takes MP3 320 and the iPhone
    can decode ALAC, but neither is audibly better than 256 kbps here; exposing
    them would violate the project's no-inaudible-size rule.
    """

    id: str
    label: str
    description: str
    codec_ids: Tuple[str, ...]
    best_codec_id: str
    best_bitrate_kbps: int
    best_sample_rate: int
    note: str
    sync_note: str = ""

    @property
    def best(self) -> Dict[str, object]:
        return {
            "codec": self.best_codec_id,
            "bitrate_kbps": self.best_bitrate_kbps,
            "sample_rate": self.best_sample_rate,
        }

    def codecs(self) -> Tuple[CodecOption, ...]:
        return tuple(_CODECS_BY_ID[codec_id] for codec_id in self.codec_ids)


TARGETS: Tuple[Target, ...] = (
    Target(
        id="usb",
        label="USB flash drive — 2011 TSX",
        description="Files on a FAT32 stick, decoded by the car's head unit.",
        codec_ids=("mp3", "aac", "wma"),
        best_codec_id="mp3",
        best_bitrate_kbps=256,
        best_sample_rate=44100,
        note=(
            "The 2011 TSX Tech Package reads MP3, WMA and AAC from a FAT32 USB "
            "stick. MP3 is the safest guarantee; the manual only guarantees AAC "
            "encoded with iTunes, so test a converted AAC file before relying on "
            "it. FLAC, ALAC and WAV cannot be played from USB."
        ),
        sync_note="Copy to a FAT32 USB stick; the app can do that as it converts.",
    ),
    Target(
        id="iphone",
        label="iPhone / iPod — 2011 TSX USB",
        description="The phone decodes; the car controls it over the USB adapter cable.",
        codec_ids=("aac", "mp3"),
        best_codec_id="aac",
        best_bitrate_kbps=256,
        best_sample_rate=44100,
        note=(
            "AAC is the best audible choice here because the phone decodes it, "
            "so the car's iTunes-only AAC caveat does not apply; MP3 also works. "
            "The iPhone can decode ALAC, but through the TSX USB/analog link it "
            "is not audibly better than AAC 256 and is about 3x larger, so it is "
            "hidden. Apple's Music app does not play WMA. Leave the USB-copy "
            "checkbox off unless you also want a stick: the car's USB AAC "
            "guarantee is iTunes-only."
        ),
        sync_note=(
            "Convert first, then add the files to the iPhone's Music library with "
            "Finder (macOS) or iTunes (Windows); the app cannot write to the "
            "phone. Connect the phone to the TSX USB adapter cable — modern "
            "Lightning iPhones need Apple's Lightning-to-30-pin adapter; USB-C "
            "iPhones need a USB-C-to-30-pin adapter and are not officially "
            "listed for this 2011 head unit."
        ),
    ),
)

_TARGETS_BY_ID: Dict[str, Target] = {target.id: target for target in TARGETS}

# Lossless containers/bit-depth/rate choices are recognised only to explain why
# they are never offered, not to accept them.
_LOSSLESS_IDS = frozenset({"flac", "alac", "wav", "aiff", "aif", "dsd", "ape", "wv"})

DEFAULT_CODEC_ID = "mp3"
DEFAULT_BITRATE_KBPS = 256
DEFAULT_SAMPLE_RATE = 44100
DEFAULT_TARGET_ID = "usb"

#: Human-readable reasons for every quality knob that is deliberately absent.
HIDDEN_OPTIONS: Tuple[Dict[str, str], ...] = (
    {
        "option": "MP3 320 kbps",
        "reason": (
            "The TSX Tech USB unit accepts 320 kbps MP3, but it sounds identical "
            "to 256 kbps in blind listening tests and only makes files about 25% "
            "larger."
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
            "The USB target cannot play ALAC at all. Even on the iPhone path it "
            "is not audibly better than AAC 256 through the TSX USB/analog link "
            "and uses about 3x the space."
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


_IPHONE_HIDDEN: Tuple[Dict[str, str], ...] = (
    {
        "option": "ALAC (lossless)",
        "reason": (
            "The iPhone can decode ALAC, but through the TSX USB/analog link it "
            "is not audibly different from AAC 256 and uses about 3x the space."
        ),
    },
    {
        "option": "WMA",
        "reason": (
            "Apple's Music app does not play WMA; on the iPhone target use AAC, "
            "which is the phone-decoded best, or MP3."
        ),
    },
)


def _hidden_for_target(target: Target) -> List[Dict[str, str]]:
    """Options absent from one target's matrix, with a target-specific reason."""
    if target.id == "usb":
        return [dict(item) for item in HIDDEN_OPTIONS]
    # Keep every global omission except ALAC (replaced with the iPhone reason)
    # and add the formats this target cannot play at all.
    hidden = [
        dict(item)
        for item in HIDDEN_OPTIONS
        if item["option"] != "ALAC (lossless)"
    ]
    hidden.extend(dict(item) for item in _IPHONE_HIDDEN)
    return hidden


def _require_target(target: object) -> Target:
    key = target.strip().lower() if isinstance(target, str) else ""
    found = _TARGETS_BY_ID.get(key)
    if found is not None:
        return found
    raise QualityError(
        f"Unknown playback target {target!r}; targets are "
        f"{sorted(_TARGETS_BY_ID)}."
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
    target: str = DEFAULT_TARGET_ID,
) -> "Preset":
    """Validate a user selection and return a car-safe :class:`Preset`.

    Raises :class:`QualityError` for anything the perceptual policy hides: MP3
    above 256 kbps, WMA above 192 kbps, lossless/hi-res formats, sample rates
    above 48 kHz, and mono or surround channel counts. It also rejects codecs
    the selected playback target cannot play at all (for example WMA on iPhone).
    """
    # Imported lazily: engine.presets imports this module at import time, so a
    # module-level import here would create a cycle.
    from .presets import Preset

    target_obj = _require_target(target)
    codec = _require_codec(codec_id)
    if codec.id not in target_obj.codec_ids:
        raise QualityError(
            f"{codec.label} is not offered for {target_obj.label}; choose one "
            f"of {sorted(target_obj.codec_ids)}."
        )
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


def validate_preset_for_target(
    preset: "Preset", target: str = DEFAULT_TARGET_ID
) -> Target:
    """Validate a named/legacy preset against the selected target matrix.

    Used for the API's named-preset path (``preset=acura-tsx-2011``) so a
    client cannot slip FLAC, 320 kbps MP3 or WMA onto the iPhone target.
    """
    target_obj = _require_target(target)
    codec = _codec_for_preset(preset)
    if codec is None:
        raise QualityError(
            f"Preset {preset.name!r} is not one of the offered lossy formats; "
            f"choose codec {sorted(_CODECS_BY_ID)} instead."
        )
    if codec.id not in target_obj.codec_ids:
        raise QualityError(
            f"{codec.label} is not offered for {target_obj.label}; choose one "
            f"of {sorted(target_obj.codec_ids)}."
        )
    kbps = _parse_bitrate_kbps(preset.bitrate)
    if kbps is not None:
        _require_bitrate(codec, kbps)
    _require_sample_rate(codec, preset.sample_rate)
    _require_channels(preset.channels)
    return target_obj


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


def spec_from_preset(preset: "Preset", target: Optional[str] = None) -> dict:
    """Summarise a preset as a flat quality spec (used by jobs/UI output)."""
    kbps = _parse_bitrate_kbps(preset.bitrate)
    codec = _codec_for_preset(preset)
    spec = {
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
    if target is not None:
        spec["target"] = target
    return spec


def _codec_payload(codec: CodecOption) -> dict:
    recommended = codec.recommended_bitrate_kbps
    return {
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


def _target_payload(target: Target) -> dict:
    return {
        "id": target.id,
        "label": target.label,
        "description": target.description,
        "best": target.best,
        "note": target.note,
        "sync_note": target.sync_note,
        "codecs": [_codec_payload(codec) for codec in target.codecs()],
        "hidden": _hidden_for_target(target),
    }


def options_payload(target: Optional[str] = None) -> dict:
    """Return the complete quality chooser payload for the web UI.

    ``targets`` carries one matrix per playback path, each with its own
    ``best`` audible selection.  The top-level ``codecs``/``hidden`` mirror the
    selected target (USB by default) for older clients, while the web UI reads
    the per-target entries and switches without a round trip.

    Every codec is perceptually justified; ``hidden`` explains each option that
    is intentionally absent so the UI can show *why* instead of offering a
    size-only or inaudible setting.
    """
    selected_target = (
        _require_target(target) if target is not None else _TARGETS_BY_ID[DEFAULT_TARGET_ID]
    )
    target_payloads = [_target_payload(item) for item in TARGETS]
    selected_payload = next(
        item for item in target_payloads if item["id"] == selected_target.id
    )

    return {
        "default": {
            "codec": DEFAULT_CODEC_ID,
            "bitrate_kbps": DEFAULT_BITRATE_KBPS,
            "sample_rate": DEFAULT_SAMPLE_RATE,
        },
        "default_target": DEFAULT_TARGET_ID,
        "codecs": selected_payload["codecs"],
        "targets": target_payloads,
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
                "48 kHz, 256 kbps for MP3/AAC and 192 kbps for WMA. The TSX Tech "
                "unit accepts MP3 up to 320 kbps and the iPhone can decode ALAC, "
                "but listening tests show no audible benefit above 256 kbps, so "
                "those settings are hidden instead of offered."
            ),
        },
        "hidden": selected_payload["hidden"],
    }
