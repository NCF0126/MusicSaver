import pytest

from engine.audio_quality import DEFAULT_BITRATE_KBPS, options_payload, spec_from_preset
from engine.presets import DEFAULT_PRESET_ID, get_preset, list_presets


def test_tsx_preset_defaults():
    p = get_preset("acura-tsx-2011")
    assert p.extension == "mp3"
    assert p.codec == "libmp3lame"
    assert p.bitrate == "256k"
    assert p.sample_rate == 44100
    assert p.channels == 2
    assert p.tag_format == "id3"
    assert p.folder_template == "{artist}/{album}"
    assert p.filename_template == "{track_number:02d} - {title}"
    assert p.max_files_warn == 700
    assert "256" in p.name


def test_default_preset_is_tsx():
    assert DEFAULT_PRESET_ID == "acura-tsx-2011"


def test_default_preset_matches_quality_matrix_default():
    # The shipped default must be exactly what the perceptual matrix recommends.
    default = options_payload()["default"]
    assert default["bitrate_kbps"] == DEFAULT_BITRATE_KBPS == 256
    spec = spec_from_preset(get_preset(DEFAULT_PRESET_ID))
    assert spec["codec"] == "libmp3lame"
    assert spec["extension"] == "mp3"
    assert spec["bitrate"] == "256k"
    assert spec["bitrate_kbps"] == default["bitrate_kbps"]
    assert spec["sample_rate"] == default["sample_rate"]
    assert spec["channels"] == 2
    assert spec["tag_format"] == "id3"


def test_unknown_preset_raises():
    with pytest.raises(KeyError):
        get_preset("does-not-exist")


def test_list_presets_contains_known_ids():
    ids = {p["id"] for p in list_presets()}
    assert {"acura-tsx-2011", "mp3-320", "wma-192", "aac-256", "flac"} <= ids


def test_yaml_overrides_are_loadable():
    # presets.yaml is present in the project root and must not break defaults.
    p = get_preset("mp3-320")
    assert p.extension == "mp3"
    assert p.bitrate == "320k"


def test_yaml_keeps_tsx_preset_at_256():
    # presets.yaml overlays the code default; both must agree on the ceiling.
    p = get_preset("acura-tsx-2011")
    assert p.bitrate == "256k"
    assert p.name == "2011 Acura TSX (USB, MP3 256)"


def test_legacy_presets_are_kept_for_back_compat():
    # The quality chooser never offers these, but CLI users still rely on them.
    assert get_preset("mp3-320").bitrate == "320k"
    flac = get_preset("flac")
    assert flac.codec == "flac"
    assert flac.bitrate is None
