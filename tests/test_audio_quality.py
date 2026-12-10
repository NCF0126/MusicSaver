"""Policy tests for the perceptually constrained audio-quality matrix.

These tests are the guard-rail against silently reintroducing inaudible or
size-only options: no 320 kbps, no lossless, no hi-res, no mono/surround.
"""

import json

import pytest

from engine.audio_quality import (
    CODECS,
    DEFAULT_BITRATE_KBPS,
    DEFAULT_CODEC_ID,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_TARGET_ID,
    MAX_BIT_DEPTH,
    MAX_CHANNELS,
    MAX_SAMPLE_RATE,
    QualityError,
    TARGETS,
    build_preset,
    options_payload,
    spec_from_preset,
    validate_preset_for_target,
)
from engine.presets import get_preset

OFFERED_EXTENSIONS = {"mp3", "m4a", "wma"}
OFFERED_FFMPEG_CODECS = {"libmp3lame", "aac", "wmav2"}
LOSSLESS_EXTENSIONS = {"flac", "wav", "alac", "aif", "aiff", "dsd", "ape"}


def test_options_payload_default_is_mp3_256_44100():
    default = options_payload()["default"]
    assert default == {"codec": "mp3", "bitrate_kbps": 256, "sample_rate": 44100}
    assert DEFAULT_CODEC_ID == "mp3"
    assert DEFAULT_BITRATE_KBPS == 256
    assert DEFAULT_SAMPLE_RATE == 44100


def test_all_offered_codecs_and_bitrates_are_capped():
    payload = options_payload()
    assert payload["codecs"], "the chooser must offer at least one codec"
    for codec in payload["codecs"]:
        assert codec["bitrates"], f"{codec['id']} offers no bitrate"
        for tier in codec["bitrates"]:
            assert tier["kbps"] <= 256, (codec["id"], tier)
            assert isinstance(tier["label"], str) and "kbps" in tier["label"]
        assert [t["kbps"] for t in codec["bitrates"]] == sorted(
            t["kbps"] for t in codec["bitrates"]
        )
        assert len({t["kbps"] for t in codec["bitrates"]}) == len(codec["bitrates"])
    # Per-codec ceilings: MP3/AAC 256, WMA 192.
    by_id = {c["id"]: c for c in payload["codecs"]}
    assert max(t["kbps"] for t in by_id["mp3"]["bitrates"]) == 256
    assert max(t["kbps"] for t in by_id["aac"]["bitrates"]) == 256
    assert max(t["kbps"] for t in by_id["wma"]["bitrates"]) == 192


def test_no_lossless_or_hires_codec_is_offered():
    payload = options_payload()
    for codec in payload["codecs"]:
        assert codec["extension"] in OFFERED_EXTENSIONS
        assert codec["extension"] not in LOSSLESS_EXTENSIONS
        assert codec["ffmpeg_codec"] in OFFERED_FFMPEG_CODECS
        assert codec["ffmpeg_codec"] != "flac"


def test_sample_rates_never_exceed_ceiling():
    payload = options_payload()
    assert {entry["hz"] for entry in payload["sample_rates"]} == {44100, 48000}
    for entry in payload["sample_rates"]:
        assert entry["hz"] <= MAX_SAMPLE_RATE
        assert entry["label"] and entry["note"]
    for codec in payload["codecs"]:
        assert codec["sample_rates"], f"{codec['id']} offers no sample rate"
        for hz in codec["sample_rates"]:
            assert hz in (44100, 48000)
            assert hz <= MAX_SAMPLE_RATE
        assert codec["sample_rates"] == sorted(codec["sample_rates"])


def test_stereo_16_bit_only_and_no_bit_depth_selector():
    payload = options_payload()
    assert payload["policy"]["max_bit_depth"] == MAX_BIT_DEPTH == 16
    assert payload["policy"]["max_channels"] == MAX_CHANNELS == 2
    assert payload["policy"]["max_sample_rate_hz"] == MAX_SAMPLE_RATE == 48000
    assert "audible" in payload["policy"]["statement"].lower()
    for codec in payload["codecs"]:
        assert codec["channels"] == 2
        # A bit depth is never a selectable option, only a fixed policy value.
        assert "bit_depth" not in codec
        assert "bit_depth" not in {
            key for tier in codec["bitrates"] for key in tier
        }
        assert "bit_depth" not in {entry for entry in codec["sample_rates"]}


def test_recommended_bitrate_is_offered_and_at_the_ceiling():
    for codec in options_payload()["codecs"]:
        recommended = codec["recommended_bitrate_kbps"]
        tiers = [t["kbps"] for t in codec["bitrates"]]
        assert recommended in tiers
        assert recommended == max(tiers)
        assert codec["approx_mb_per_min"] > 0
        assert codec["note"]


def test_hidden_options_explain_every_omission():
    hidden = options_payload()["hidden"]
    assert hidden, "the chooser must document what it deliberately hides"
    for item in hidden:
        assert set(item) == {"option", "reason"}
        assert item["option"].strip()
        assert item["reason"].strip()
    text = " ".join(f'{item["option"]} {item["reason"]}' for item in hidden)
    lowered = text.lower()
    for needle in ("320", "flac", "wav", "alac", "24-bit", "khz", "channel", "mono"):
        assert needle in lowered, f"hidden list never mentions {needle!r}"
    assert any("size" in item["reason"].lower() for item in hidden)


def test_options_payload_is_json_serialisable():
    json.dumps(options_payload())


def test_build_preset_accepts_every_valid_combination():
    for codec in CODECS:
        for kbps in codec.bitrates:
            for hz in codec.sample_rates:
                preset = build_preset(codec.id, kbps, hz)
                assert preset.id == f"custom-{codec.id}-{kbps}-{hz}"
                assert preset.extension == codec.extension
                assert preset.codec == codec.ffmpeg_codec
                assert preset.bitrate == f"{kbps}k"
                assert preset.sample_rate == hz
                assert preset.channels == 2
                assert preset.tag_format == codec.tag_format
                assert preset.folder_template == "{artist}/{album}"
                assert preset.filename_template == "{track_number:02d} - {title}"
                assert preset.max_files_warn == 700
                assert list(preset.extra_ffmpeg_args) == list(codec.extra_ffmpeg_args)
                assert str(kbps) in preset.name
                spec = spec_from_preset(preset)
                assert spec["codec"] == codec.ffmpeg_codec
                assert spec["label"] == codec.label
                assert spec["extension"] == codec.extension
                assert spec["bitrate"] == f"{kbps}k"
                assert spec["bitrate_kbps"] == kbps
                assert spec["sample_rate"] == hz
                assert spec["channels"] == 2
                assert spec["tag_format"] == codec.tag_format
                assert spec["approx_mb_per_min"] == pytest.approx(kbps * 0.0075, abs=0.01)


@pytest.mark.parametrize(
    "codec_id,kbps,hz",
    [
        ("mp3", 320, 44100),   # above the MP3 perceptual ceiling
        ("mp3", 384, 44100),
        ("mp3", 96, 44100),    # not an offered tier
        ("wma", 256, 44100),   # above the WMA ceiling
        ("wma", 320, 44100),
        ("wma", 192, 48000),   # WMA is 44.1 kHz only here
        ("mp3", 256, 96000),   # above the 48 kHz ceiling
        ("mp3", 256, 88200),
        ("mp3", 256, 32000),   # not an offered rate
        ("flac", 256, 44100),  # lossless is hidden
        ("alac", 256, 44100),
        ("wav", 256, 44100),
        ("opus", 192, 48000),  # unknown codec
        ("not-a-codec", 256, 44100),
    ],
)
def test_build_preset_rejects_out_of_policy_options(codec_id, kbps, hz):
    with pytest.raises(QualityError):
        build_preset(codec_id, kbps, hz)


@pytest.mark.parametrize("channels", [1, 3, 6])
def test_build_preset_rejects_non_stereo(channels):
    with pytest.raises(QualityError):
        build_preset("mp3", 256, 44100, channels=channels)


def test_build_preset_accepts_preset_style_bitrate_strings():
    # Downstream job code may hand over Preset.bitrate ("256k") directly.
    preset = build_preset("mp3", "256k", "44100")
    assert preset.bitrate == "256k"
    assert preset.sample_rate == 44100


@pytest.mark.parametrize("bad", [256.5, "256.5", True, None, "fast", 320.0])
def test_build_preset_rejects_non_integral_or_nonsense_numbers(bad):
    with pytest.raises(QualityError):
        build_preset("mp3", bad, 44100)


def test_quality_error_is_a_value_error():
    assert issubclass(QualityError, ValueError)
    with pytest.raises(ValueError):
        build_preset("flac", 256, 44100)


def test_quality_error_messages_explain_the_policy():
    with pytest.raises(QualityError, match="256"):
        build_preset("mp3", 320, 44100)
    with pytest.raises(QualityError, match="[Ll]ossless"):
        build_preset("flac", 256, 44100)
    with pytest.raises(QualityError, match="48"):
        build_preset("mp3", 256, 96000)
    with pytest.raises(QualityError, match="stereo"):
        build_preset("mp3", 256, 44100, channels=1)


def test_build_preset_default_matches_shipped_preset():
    default = build_preset(DEFAULT_CODEC_ID, DEFAULT_BITRATE_KBPS, DEFAULT_SAMPLE_RATE)
    shipped = get_preset("acura-tsx-2011")
    assert default.extension == shipped.extension
    assert default.codec == shipped.codec
    assert default.bitrate == shipped.bitrate == "256k"
    assert default.sample_rate == shipped.sample_rate
    assert default.channels == shipped.channels
    assert default.tag_format == shipped.tag_format
    assert default.folder_template == shipped.folder_template
    assert default.filename_template == shipped.filename_template
    assert default.max_files_warn == shipped.max_files_warn


def test_spec_from_legacy_preset_is_reported_but_not_offered():
    # CLI back-compat presets still produce a spec, but the UI never offers them.
    legacy = spec_from_preset(get_preset("mp3-320"))
    assert legacy["bitrate_kbps"] == 320
    assert legacy["tag_format"] == "id3"
    flac = spec_from_preset(get_preset("flac"))
    assert flac["bitrate"] is None
    assert flac["bitrate_kbps"] is None
    assert flac["approx_mb_per_min"] is None
    aac = spec_from_preset(get_preset("aac-256"))
    assert aac["label"] == "AAC (M4A)"
    assert aac["tag_format"] == "mp4"


# ---------------------------------------------------------------------------
# Playback targets: USB flash drive vs iPhone/iPod
# ---------------------------------------------------------------------------


def test_targets_are_usb_and_iphone_with_audible_best_picks():
    assert [target.id for target in TARGETS] == ["usb", "iphone"]
    payload = options_payload()
    assert payload["default_target"] == DEFAULT_TARGET_ID == "usb"
    by_id = {target["id"]: target for target in payload["targets"]}
    assert by_id["usb"]["best"] == {
        "codec": "mp3",
        "bitrate_kbps": 256,
        "sample_rate": 44100,
    }
    assert by_id["iphone"]["best"] == {
        "codec": "aac",
        "bitrate_kbps": 256,
        "sample_rate": 44100,
    }
    assert {codec["id"] for codec in by_id["usb"]["codecs"]} == {"mp3", "aac", "wma"}
    assert {codec["id"] for codec in by_id["iphone"]["codecs"]} == {"aac", "mp3"}


def test_iphone_matrix_hides_wma_and_alac_with_iphone_reasons():
    iphone = next(
        target for target in options_payload()["targets"] if target["id"] == "iphone"
    )
    hidden = {item["option"]: item["reason"] for item in iphone["hidden"]}
    assert "WMA" in hidden and "Apple" in hidden["WMA"]
    assert "ALAC (lossless)" in hidden
    assert "iPhone" in hidden["ALAC (lossless)"] or "3x" in hidden["ALAC (lossless)"]
    # MP3 320 remains hidden on both targets; the USB matrix does not offer it.
    assert "MP3 320 kbps" in hidden
    for codec in iphone["codecs"]:
        assert all(tier["kbps"] <= 256 for tier in codec["bitrates"])


def test_options_payload_can_be_filtered_by_target():
    iphone = options_payload("iphone")
    assert [codec["id"] for codec in iphone["codecs"]] == ["aac", "mp3"]
    assert iphone["hidden"]  # the iPhone-specific list is returned
    with pytest.raises(QualityError, match="Unknown playback target"):
        options_payload("carrier-pigeon")


def test_build_preset_rejects_codecs_the_target_cannot_play():
    with pytest.raises(QualityError, match="not offered for"):
        build_preset("wma", 192, 44100, target="iphone")
    # Both codecs the iPhone path can play are accepted.
    iphone_aac = build_preset("aac", 256, 44100, target="iphone")
    assert iphone_aac.extension == "m4a"
    assert iphone_aac.bitrate == "256k"
    iphone_mp3 = build_preset("mp3", 256, 44100, target="iphone")
    assert iphone_mp3.extension == "mp3"


def test_build_preset_unknown_target_is_explained():
    with pytest.raises(QualityError, match="Unknown playback target"):
        build_preset("mp3", 256, 44100, target="tape-deck")


def test_validate_preset_for_target_guards_the_named_preset_path():
    validate_preset_for_target(get_preset("acura-tsx-2011"), "usb")
    validate_preset_for_target(get_preset("acura-tsx-2011"), "iphone")
    validate_preset_for_target(get_preset("acura-tsx-2011-safe"), "iphone")
    with pytest.raises(QualityError, match="not offered for"):
        validate_preset_for_target(get_preset("wma-192"), "iphone")
    with pytest.raises(QualityError, match="not one of the offered"):
        validate_preset_for_target(get_preset("flac"), "usb")
    with pytest.raises(QualityError, match="256"):
        validate_preset_for_target(get_preset("mp3-320"), "usb")


def test_spec_from_preset_can_carry_the_target():
    spec = spec_from_preset(get_preset("acura-tsx-2011"), target="usb")
    assert spec["target"] == "usb"
    assert spec_from_preset(get_preset("acura-tsx-2011")).get("target") is None
