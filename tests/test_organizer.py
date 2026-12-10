from engine.models import Track
from engine.organizer import relative_path, unique_path
from engine.presets import get_preset


def _as_posix(p):
    return str(p).replace("\\", "/")


def test_relative_path_full():
    t = Track(title="Song (Official Video)", artist="Art", album="Alb", track_number=3)
    rel = relative_path(t, get_preset("acura-tsx-2011"))
    assert _as_posix(rel) == "Art/Alb/03 - Song.mp3"


def test_relative_path_missing_album_and_number():
    t = Track(title="Song", artist="Art")
    rel = relative_path(t, get_preset("acura-tsx-2011"))
    # No track number -> no meaningless "00 - " prefix.
    assert _as_posix(rel) == "Art/Unknown Album/Song.mp3"


def test_relative_path_illegal_chars():
    t = Track(title='A/B:C*D?', artist="E|F", album="G", track_number=1)
    rel = relative_path(t, get_preset("acura-tsx-2011"))
    names = _as_posix(rel)
    assert not any(ch in names for ch in '/\\:*?"<>|') or names.count("/") == 2


def test_unique_path_collision(tmp_path):
    t = Track(title="Song", artist="Art", album="Alb", track_number=1)
    rel = relative_path(t, get_preset("acura-tsx-2011"))
    first = unique_path(tmp_path, rel)
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text("x")
    second = unique_path(tmp_path, rel)
    assert second.name == "01 - Song (2).mp3"


# ---------------------------------------------------------------------------
# Catalogue overrides: the manifest has no album column, so the tree must be
# able to take artist/album/title from the resolved catalogue metadata.
# ---------------------------------------------------------------------------


def test_relative_path_catalogue_overrides_build_the_album_folder():
    # CSV row as the rebuild manifest really looks: no album at all.
    t = Track(title="Song (Official Video)", artist="Art", track_number=3)
    rel = relative_path(
        t, get_preset("acura-tsx-2011"), title="Song", album="Nevermind", artist="Nirvana"
    )
    assert _as_posix(rel) == "Nirvana/Nevermind/03 - Song.mp3"
    # The input row is untouched: overrides never mutate the Track.
    assert t.album == "" and t.artist == "Art" and t.title == "Song (Official Video)"


def test_relative_path_without_catalogue_album_falls_back_to_csv_album():
    t = Track(title="Song", artist="Art", album="CSV Album", track_number=1)
    # title/artist come from the catalogue, album does not exist there.
    rel = relative_path(t, get_preset("acura-tsx-2011"), title="Song", album=None, artist="Nirvana")
    assert _as_posix(rel) == "Nirvana/CSV Album/01 - Song.mp3"


def test_relative_path_empty_catalogue_album_and_no_csv_album_is_unknown_album():
    t = Track(title="Song", artist="Art")
    rel = relative_path(t, get_preset("acura-tsx-2011"), title="Song", album="", artist="Nirvana")
    assert _as_posix(rel) == "Nirvana/Unknown Album/Song.mp3"


def test_relative_path_catalogue_values_are_sanitised():
    t = Track(title="Song", artist="Art", track_number=1)
    rel = relative_path(
        t, get_preset("acura-tsx-2011"), title="Song", album="AC/DC: Live?", artist="Art|ist"
    )
    names = _as_posix(rel)
    assert names.count("/") == 2  # only the two folder separators
    assert not any(ch in names.replace("/", "") for ch in '\\:*?"<>|')
