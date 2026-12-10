from engine.text import (
    clean_title,
    normalize,
    normalize_artist,
    normalize_compact,
    safe_component,
    sanitize_filename,
    smart_component,
    split_features,
)


def test_clean_title_strips_junk():
    assert clean_title("Song (Official Video)") == "Song"
    assert clean_title("Song [Official Music Video]") == "Song"
    assert clean_title("Song (Official Audio)") == "Song"
    assert clean_title("Song (Lyrics)") == "Song"
    assert clean_title("Song - Official Video") == "Song"


def test_clean_title_keeps_real_parentheticals():
    assert clean_title("Song (Remix)") == "Song (Remix)"
    assert clean_title("Song (Live)") == "Song (Live)"


def test_normalize():
    assert normalize("The  Artist!") == "the artist"
    assert normalize("Phonk ツ") == "phonk"
    # A currency glyph is a stylised letter in artist names, not a separator.
    assert normalize("Ke$ha") == "kesha"


def test_normalize_artist_equivalences():
    assert normalize_artist("Joan Jett & The Blackhearts") == "joan jett and the blackhearts"
    assert normalize_artist("Joan Jett and the Blackhearts") == "joan jett and the blackhearts"
    assert normalize_artist("Kesha") == "kesha"
    assert normalize_artist("Ke$ha") == "kesha"
    assert normalize_artist("AC/DC") == "acdc"
    assert normalize_artist("ACDC") == "acdc"
    assert normalize_artist("T-Pain") == "tpain"
    assert normalize_artist("TPain") == "tpain"
    assert normalize_artist("A$AP Rocky") == "asap rocky"
    assert normalize_artist("The Beatles") == "the beatles"


def test_normalize_compact_keeps_words_apart_but_drops_punctuation():
    assert normalize_compact("Ke$ha") == "kesha"
    assert normalize_compact("AC/DC") == "acdc"
    assert normalize_compact("T-Pain") == "tpain"
    assert normalize_compact("Jay-Z") == "jayz"
    assert normalize_compact("Joan Jett & The Blackhearts") == "joan jett the blackhearts"


def test_sanitize_filename_removes_illegal_chars():
    out = sanitize_filename('a/b\\c:d*e?f"g<h>i|j')
    assert not any(ch in out for ch in '/\\:*?"<>|')
    assert sanitize_filename("") == "Unknown"


def test_safe_component_caps_length():
    assert len(safe_component("x" * 200, max_len=48)) <= 48


def test_split_features():
    primary, features = split_features("A feat. B", "Title")
    assert primary == "A"
    assert "B" in features


def test_empty_brackets_from_transliteration_are_removed():
    # Korean/Cyrillic in a catalogue title has no ASCII equivalent; the fold
    # leaves "()" behind, which must not become an empty pair in the path.
    assert sanitize_filename("Gangnam Style (강남스타일)") == "Gangnam Style"
    assert smart_component("Benz Truck (гелик)") == "Benz Truck"
