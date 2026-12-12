import pytest

from engine.presets import DEFAULT_PRESET_ID, get_preset, list_presets


def test_tsx_preset_defaults():
    p = get_preset("acura-tsx-2011")
    assert p.extension == "mp3"
    assert p.codec == "libmp3lame"
    assert p.bitrate == "320k"
    assert p.sample_rate == 44100
    assert p.tag_format == "id3"
    assert p.folder_template == "{artist}/{album}"


def test_default_preset_is_tsx():
    assert DEFAULT_PRESET_ID == "acura-tsx-2011"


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
