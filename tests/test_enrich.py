"""Deezer catalogue truth: studio-take selection, duration window, explicit.

No test in this file touches the network: each MetadataLookup is given a fake
``fetch`` callable (see tests/conftest.py, which disables enrichment globally).
"""

import pytest

from engine.enrich import (
    MetadataLookup,
    TrackMetadata,
    artists_match,
    duration_matches,
    take_kind,
)

STUDIO = {
    "title": "Come As You Are",
    "duration": 219,
    "explicit_lyrics": False,
    "artist": {"id": 415, "name": "Nirvana"},
    "album": {"id": 101, "title": "Nevermind"},
}
LIVE = {
    "title": "Come As You Are (Live)",
    "duration": 262,
    # An explicit live take used to beat the studio recording in _pick because
    # explicit was the second sort key.
    "explicit_lyrics": True,
    "artist": {"id": 415, "name": "Nirvana"},
    "album": {"id": 202, "title": "MTV Unplugged in New York"},
}


def _lookup(tmp_path, results, album_payload=None):
    payload = album_payload or {"genres": {"data": []}, "explicit_lyrics": False}

    def fetch(url):
        if "/search" in url:
            return {"data": list(results)}
        if "/album/" in url:
            return dict(payload)
        return {"data": []}

    return MetadataLookup(
        cache_path=tmp_path / "metadata_cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )


# -- studio take beats a live/remix variant -----------------------------------


def test_pick_prefers_studio_take_over_explicit_live_variant(tmp_path):
    lookup = _lookup(tmp_path, [LIVE, STUDIO])
    picked = lookup._pick("Nirvana", "Come As You Are", "", [LIVE, STUDIO])
    assert picked is not None
    assert picked["title"] == "Come As You Are"
    assert picked["album"]["title"] == "Nevermind"


def test_pick_prefers_live_when_the_csv_album_names_the_live_release(tmp_path):
    lookup = _lookup(tmp_path, [STUDIO, LIVE])
    picked = lookup._pick(
        "Nirvana", "Come As You Are", "MTV Unplugged in New York", [STUDIO, LIVE]
    )
    # Empty album -> studio (covered above); an album that *is* the live
    # release is an explicit request for that recording.
    assert picked is not None
    assert picked["title"] == "Come As You Are (Live)"


def test_pick_honours_a_requested_live_version(tmp_path):
    lookup = _lookup(tmp_path, [STUDIO, LIVE])
    picked = lookup._pick(
        "Nirvana", "Come As You Are (Live)", "", [STUDIO, LIVE]
    )
    assert picked is not None
    assert picked["title"] == "Come As You Are (Live)"


def test_pick_refuses_a_different_artist(tmp_path):
    lookup = _lookup(tmp_path, [STUDIO])
    kylesa = dict(STUDIO, artist={"name": "Kylesa"})
    assert lookup._pick("Nirvana", "Come As You Are", "", [kylesa]) is None


def test_lookup_returns_studio_album_and_artist(tmp_path):
    lookup = _lookup(tmp_path, [LIVE, STUDIO])
    metadata = lookup.lookup("Nirvana", "Come As You Are")
    assert metadata is not None
    assert metadata.title == "Come As You Are"
    assert metadata.album == "Nevermind"
    assert metadata.artist == "Nirvana"
    assert metadata.duration == 219.0
    assert metadata.explicit is False


def test_lookup_uses_album_level_explicit_fallback(tmp_path):
    track_result = {
        "title": "Gin and Juice",
        "duration": 210,
        "artist": {"name": "Snoop Dogg"},
        "album": {"id": 55, "title": "Doggystyle"},
    }
    lookup = _lookup(
        tmp_path,
        [track_result],
        album_payload={"genres": {"data": []}, "explicit_lyrics": True},
    )
    metadata = lookup.lookup("Snoop Dogg", "Gin and Juice")
    assert metadata is not None
    assert metadata.explicit is True


# -- duration window ----------------------------------------------------------


def test_duration_matches_uses_max_of_10s_and_4_percent():
    # 316 s catalogue -> tolerance max(10, 12.64) = 12.64 s.
    assert duration_matches(316.0, 316.0) is True
    assert duration_matches(328.64, 316.0) is True
    assert duration_matches(328.65, 316.0) is False
    assert duration_matches(303.36, 316.0) is True
    assert duration_matches(303.35, 316.0) is False


def test_duration_matches_absolute_floor_for_short_songs():
    # 100 s catalogue -> 4% is 4 s, so the 10 s absolute floor decides.
    assert duration_matches(110.0, 100.0) is True
    assert duration_matches(110.01, 100.0) is False


def test_duration_matches_unknown_duration_is_not_a_mismatch():
    assert duration_matches(None, 316.0) is True
    assert duration_matches(5174.0, None) is True
    assert duration_matches("not-a-number", 316.0) is True


def test_five_thousand_second_upload_is_not_the_316_second_song():
    assert duration_matches(5174.0, 316.0) is False


# -- artist normalization -----------------------------------------------------


def test_artists_match_rejects_other_act_on_topic_channel():
    assert artists_match("Nirvana", "Kylesa - Topic") is False
    assert artists_match("Stevie Nicks", "Tiffany - Topic") is False
    assert artists_match("Nirvana", "Nirvana Tribute Band") is False


def test_artists_match_accepts_official_channel_spellings():
    assert artists_match("Nirvana", "Nirvana - Topic") is True
    assert artists_match("Nirvana", "NirvanaVEVO") is True
    assert artists_match("Eminem", "EminemMusic") is True
    assert artists_match("Nirvana", "Nirvana") is True
    assert artists_match("The Beatles", "Beatles") is True


def test_artists_match_handles_featured_and_collaborating_artists():
    assert artists_match("Nirvana feat. Dave Grohl", "Nirvana") is True
    assert artists_match("Kendrick Lamar", "Kendrick Lamar, Jay Rock") is True
    assert artists_match("Stevie Nicks", "Stevie Nicks & Tom Petty") is True


def test_track_metadata_roundtrips_catalogue_fields():
    metadata = TrackMetadata(
        explicit=True,
        album="Nevermind",
        artist="Nirvana",
        title="Come As You Are",
        duration=219.0,
    )
    clone = TrackMetadata.from_dict(metadata.as_dict())
    assert clone == metadata


# -- studio-take fallback when Deezer's search buries the record ---------------

STUDIO_ALBUM = {
    "id": 1252979,
    "title": "Nevermind (Deluxe Edition)",
    "artist": {"id": 415, "name": "Nirvana"},
    "type": "album",
}
STUDIO_ALBUM_TRACK = {
    "id": 13693499,
    "title": "Come As You Are",
    "title_short": "Come As You Are",
    "title_version": "",
    "duration": 218,
    "explicit_lyrics": False,
    "artist": {"id": 415, "name": "Nirvana"},
}
REMASTERED_TRACK = {
    "id": 270615253,
    "title": "Come As You Are (Remastered 2021)",
    "title_short": "Come As You Are",
    "title_version": "(Remastered 2021)",
    "duration": 218,
    "explicit_lyrics": False,
    "artist": {"id": 415, "name": "Nirvana"},
    "album": {"id": 270615252, "title": "Nevermind (30th Anniversary Super Deluxe)"},
}


def _fallback_fetch(url):
    if "/search/album" in url:
        return {"data": [STUDIO_ALBUM]}
    if "/album/1252979/tracks" in url:
        return {"data": [STUDIO_ALBUM_TRACK]}
    if "/album/1252979" in url:
        return {"genres": {"data": [{"name": "Rock"}]}, "explicit_lyrics": False}
    if "/artist/415/top" in url:
        return {"data": [REMASTERED_TRACK]}
    if "/search" in url:
        return {"data": [LIVE]}
    return {"data": []}


def test_lookup_finds_studio_recording_via_csv_album_when_search_is_all_live(tmp_path):
    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=_fallback_fetch,
    )
    metadata = lookup.lookup("Nirvana", "Come As You Are", "Nevermind")
    assert metadata is not None
    assert metadata.title == "Come As You Are"
    assert metadata.album == "Nevermind (Deluxe Edition)"
    assert metadata.duration == 218.0
    assert metadata.explicit is False


def test_lookup_finds_studio_recording_via_artist_top_without_album(tmp_path):
    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=_fallback_fetch,
    )
    metadata = lookup.lookup("Nirvana", "Come As You Are")
    assert metadata is not None
    # The remaster is the same studio recording; its neutral edition label is
    # dropped from the title, the catalogue release stays truthful.
    assert metadata.title == "Come As You Are"
    assert metadata.album == "Nevermind (30th Anniversary Super Deluxe)"
    assert metadata.duration == 218.0


def test_lookup_keeps_a_requested_remix_title(tmp_path):
    remix = {
        "id": 42,
        "title": "Around the World (I:Cube Remix)",
        "title_short": "Around the World",
        "title_version": "(I:Cube Remix)",
        "duration": 378,
        "explicit_lyrics": False,
        "artist": {"id": 27, "name": "Daft Punk"},
        "album": {"id": 88, "title": "Homework (25th Anniversary Edition)"},
    }

    def fetch(url):
        if "/search" in url:
            return {"data": [remix]}
        if "/album/88" in url:
            return {"genres": {"data": [{"name": "Dance"}]}, "explicit_lyrics": False}
        return {"data": []}

    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )
    metadata = lookup.lookup(
        "Daft Punk", "Around the World (I:Cube Remix)", "Homework (25th Anniversary Edition)"
    )
    assert metadata is not None
    assert metadata.title == "Around the World (I:Cube Remix)"
    assert metadata.duration == 378.0


def test_live_in_the_song_name_is_not_a_live_version():
    # Version identity must come from a bracketed suffix, never from the words
    # of the song/album title.
    assert take_kind("Live Forever") == ""
    assert take_kind("Oasis - Live Forever (Official Video)") == ""
    assert take_kind("Dying to Live", "Dying to Live") == ""
    assert take_kind("Long Live A$AP", "LONG.LIVE.A$AP (Deluxe Edition)") == ""
    # ... while real version/release markers are still detected.
    assert take_kind("Come As You Are (Live)") == "live"
    assert take_kind("Song", "MTV Unplugged in New York") == "live"
    assert take_kind("Song", "Live at Reading") == "live"
    assert take_kind("Song", "Stop Making Sense (Live)") == "live"
    assert take_kind("Around the World (I:Cube Remix)") == "remix"


# -- CSV qualifiers: feat./remaster are packaging, remix/live are recordings ---

ALLEYEZ = {
    "id": 1,
    "title": "All Eyez On Me",
    "title_short": "All Eyez On Me",
    "title_version": "",
    "duration": 307,
    "explicit_lyrics": True,
    "artist": {"id": 2, "name": "2Pac"},
    "album": {"id": 3, "title": "All Eyez On Me"},
}


def _single_track_lookup(tmp_path, track, urls=None, album_explicit=False):
    def fetch(url):
        if urls is not None:
            urls.append(url)
        if "/search" in url:
            return {"data": [track]}
        if "/album/" in url:
            return {
                "genres": {"data": [{"name": "Hip-Hop"}]},
                "explicit_lyrics": album_explicit,
            }
        return {"data": []}

    return MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )


def test_feat_title_resolves_to_base_catalogue_record(tmp_path):
    urls = []
    lookup = _single_track_lookup(tmp_path, ALLEYEZ, urls=urls)
    metadata = lookup.lookup("2Pac", "All Eyez On Me (feat. Big Syke)")
    assert metadata is not None
    assert metadata.title == "All Eyez On Me"
    assert metadata.album == "All Eyez On Me"
    assert metadata.duration == 307.0
    assert metadata.explicit is True
    # The credit list is not part of the search query, so Deezer's relevance
    # ranking cannot hide the record behind the qualifier.
    import urllib.parse

    search_urls = [urllib.parse.unquote(u) for u in urls if "/search?" in u]
    assert search_urls
    assert all("feat" not in url.lower() for url in search_urls)


def test_remaster_title_resolves_to_the_studio_record(tmp_path):
    studio = {
        "id": 10,
        "title": "About A Girl",
        "title_short": "About A Girl",
        "title_version": "",
        "duration": 168,
        "explicit_lyrics": False,
        "artist": {"id": 415, "name": "Nirvana"},
        "album": {"id": 11, "title": "Bleach"},
    }
    live = {
        "id": 12,
        "title": "About A Girl (Live)",
        "title_short": "About A Girl",
        "title_version": "(Live)",
        "duration": 214,
        # An explicit live take must not outrank the studio recording.
        "explicit_lyrics": True,
        "artist": {"id": 415, "name": "Nirvana"},
        "album": {"id": 13, "title": "MTV Unplugged in New York"},
    }

    def fetch(url):
        if "/search" in url:
            return {"data": [live, studio]}
        if "/album/" in url:
            return {"genres": {"data": [{"name": "Rock"}]}, "explicit_lyrics": False}
        return {"data": []}

    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )
    metadata = lookup.lookup("Nirvana", "About a Girl (Remastered)")
    assert metadata is not None
    assert metadata.title == "About A Girl"
    assert metadata.album == "Bleach"
    assert metadata.duration == 168.0
    assert metadata.explicit is False


def test_feat_and_remaster_combined_still_matches(tmp_path):
    record = {
        "id": 20,
        "title": "Come On (feat. Sadat X)",
        "title_short": "Come On",
        "title_version": "",
        "duration": 277,
        "explicit_lyrics": True,
        "artist": {"id": 21, "name": "The Notorious B.I.G."},
        "album": {"id": 22, "title": "Born Again"},
    }
    lookup = _single_track_lookup(tmp_path, record)
    metadata = lookup.lookup(
        "The Notorious B.I.G.", "Come On (feat. Sadat X) [2005 Remaster]"
    )
    assert metadata is not None
    # The catalogue's own title keeps the credit; only matching ignores it.
    assert metadata.title == "Come On (feat. Sadat X)"
    assert metadata.album == "Born Again"
    assert metadata.duration == 277.0
    assert metadata.explicit is True


def test_remix_title_still_prefers_the_remix_record(tmp_path):
    base = {
        "id": 30,
        "title": "Around the World",
        "title_short": "Around the World",
        "title_version": "",
        "duration": 428,
        "explicit_lyrics": False,
        "artist": {"id": 27, "name": "Daft Punk"},
        "album": {"id": 31, "title": "Homework"},
    }
    remix = {
        "id": 32,
        "title": "Around the World (I:Cube Remix)",
        "title_short": "Around the World",
        "title_version": "(I:Cube Remix)",
        "duration": 378,
        "explicit_lyrics": False,
        "artist": {"id": 27, "name": "Daft Punk"},
        "album": {"id": 33, "title": "Homework (25th Anniversary Edition)"},
    }

    def fetch(url):
        if "/search" in url:
            return {"data": [base, remix]}
        if "/album/" in url:
            return {"genres": {"data": [{"name": "Dance"}]}, "explicit_lyrics": False}
        return {"data": []}

    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )
    metadata = lookup.lookup("Daft Punk", "Around the World (I:Cube Remix)")
    assert metadata is not None
    assert metadata.title == "Around the World (I:Cube Remix)"
    assert metadata.album == "Homework (25th Anniversary Edition)"
    assert metadata.duration == 378.0


def test_feat_title_with_remix_suffix_still_prefers_the_remix(tmp_path):
    base = {
        "id": 40,
        "title": "Cinema (feat. Gary Go)",
        "title_short": "Cinema",
        "title_version": "",
        "duration": 210,
        "explicit_lyrics": False,
        "artist": {"id": 41, "name": "Benny Benassi"},
        "album": {"id": 42, "title": "Cinema"},
    }
    remix = {
        "id": 43,
        "title": "Cinema (feat. Gary Go) (Skrillex Remix)",
        "title_short": "Cinema (feat. Gary Go)",
        "title_version": "(Skrillex Remix)",
        "duration": 307,
        "explicit_lyrics": False,
        "artist": {"id": 41, "name": "Benny Benassi"},
        "album": {"id": 44, "title": "Cinema (feat. Gary Go) (Pt. 2)"},
    }

    def fetch(url):
        if "/search" in url:
            return {"data": [base, remix]}
        if "/album/" in url:
            return {"genres": {"data": [{"name": "Dance"}]}, "explicit_lyrics": False}
        return {"data": []}

    lookup = MetadataLookup(
        cache_path=tmp_path / "cache.json",
        enabled=True,
        min_interval=0.0,
        fetch=fetch,
    )
    metadata = lookup.lookup("Benny Benassi", "Cinema (feat. Gary Go) [Skrillex Remix]")
    assert metadata is not None
    assert "Skrillex Remix" in metadata.title
    assert metadata.duration == 307.0


def test_match_title_drops_packaging_but_keeps_identifying_versions():
    from engine.enrich import _match_title

    assert _match_title("All Eyez On Me (feat. Big Syke)") == "All Eyez On Me"
    assert _match_title("Song (ft. Guest & Other)") == "Song"
    assert _match_title("Song (with Guest Artist)") == "Song"
    # A credit list stays a credit even when a name contains a take word.
    assert _match_title("Song (feat. Live)") == "Song"
    assert _match_title("Bad (2012 Remaster)") == "Bad"
    assert _match_title("Song (2015 Remastered Version)") == "Song"
    assert _match_title("Song - 2011 Remaster") == "Song"
    assert _match_title("Song (Deluxe Edition)") == "Song"
    assert _match_title("Song (Album Version)") == "Song"
    assert _match_title("Song (feat. Guest) [Remastered 2011]") == "Song"
    # Identifying versions survive normalisation.
    assert _match_title("Around the World (I:Cube Remix)") == "Around the World (I:Cube Remix)"
    assert _match_title("Song (Live)") == "Song (Live)"
    assert _match_title("Song (Acoustic)") == "Song (Acoustic)"
    assert _match_title("Song (Extended Mix)") == "Song (Extended Mix)"
    assert _match_title("Song (Instrumental)") == "Song (Instrumental)"
    assert _match_title("Song (Sped Up)") == "Song (Sped Up)"
    assert _match_title("Song (Slowed Down)") == "Song (Slowed Down)"


def test_stale_cache_version_is_ignored_but_negatives_are_still_cached(tmp_path):
    import json

    from engine.enrich import CACHE_VERSION

    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                # v2 shipped with false negatives for artists spelled
                # "Joan Jett and the Blackhearts" / "Ke$ha"; it must not be
                # silently reused now that artist equivalence is fixed.
                "version": 2,
                "tracks": {
                    # False negative written by the old matcher.
                    "2pac|all eyez on me feat big syke": {"missing": True},
                    # Stale wrong positive: the live take was selected before
                    # the studio-take ranking existed.
                    "nirvana|come as you are": {
                        "source": "deezer",
                        "title": "Come As You Are (Live)",
                        "album": "MTV Unplugged In New York",
                        "artist": "Nirvana",
                        "duration": 254.0,
                        "explicit": True,
                    },
                },
                "albums": {},
            }
        )
    )
    calls = []

    def fetch(url):
        calls.append(url)
        if "/search?" in url:
            return {"data": [ALLEYEZ]}
        if "/album/" in url:
            return {"genres": {"data": []}, "explicit_lyrics": True}
        return {"data": []}

    lookup = MetadataLookup(
        cache_path=cache, enabled=True, min_interval=0.0, fetch=fetch
    )
    metadata = lookup.lookup("2Pac", "All Eyez On Me (feat. Big Syke)")
    assert metadata is not None, "stale version-1 negative must not mask the record"
    assert calls, "the old cache must be ignored (re-queried)"
    lookup.flush()

    cached = json.loads(cache.read_text())
    assert cached["version"] == CACHE_VERSION
    assert cached["tracks"]["2pac|all eyez on me feat big syke"]["title"] == "All Eyez On Me"
    # The stale live-take positive was not carried into the new cache either.
    assert "nirvana|come as you are" not in cached["tracks"]

    # Positive results from the current cache version are reused without a
    # request, and negative caching still stores misses for later runs.
    reused = []
    lookup2 = MetadataLookup(
        cache_path=cache,
        enabled=True,
        min_interval=0.0,
        fetch=lambda url: reused.append(url) or {"data": []},
    )
    assert lookup2.lookup("2Pac", "All Eyez On Me (feat. Big Syke)").title == "All Eyez On Me"
    assert reused == []

    misses = []

    def empty_fetch(url):
        misses.append(url)
        return {"data": []}

    neg_cache = tmp_path / "neg.json"
    lookup3 = MetadataLookup(
        cache_path=neg_cache, enabled=True, min_interval=0.0, fetch=empty_fetch
    )
    assert lookup3.lookup("Nobody At All", "Absolutely Nothing") is None
    lookup3.flush()
    stored = json.loads(neg_cache.read_text())["tracks"]
    assert stored and all(entry.get("missing") for entry in stored.values())

    before = len(misses)
    lookup4 = MetadataLookup(
        cache_path=neg_cache,
        enabled=True,
        min_interval=0.0,
        fetch=lambda url: misses.append(url) or {"data": []},
    )
    assert lookup4.lookup("Nobody At All", "Absolutely Nothing") is None
    assert len(misses) == before, "cached misses must not be re-queried"

# -- artist-name equivalence: same act, different commercial spelling ---------


def test_artists_match_treats_ampersand_and_and_as_the_same_act():
    assert artists_match("Joan Jett & The Blackhearts", "Joan Jett and the Blackhearts") is True
    assert artists_match("Joan Jett and the Blackhearts", "Joan Jett & The Blackhearts") is True
    assert artists_match("Simon & Garfunkel", "Simon and Garfunkel") is True
    # An omitted conjunction is still the same whole name, never a substring.
    assert artists_match("Joan Jett The Blackhearts", "Joan Jett and the Blackhearts") is True


def test_artists_match_treats_stylised_and_plain_spellings_as_the_same_act():
    assert artists_match("Kesha", "Ke$ha") is True
    assert artists_match("Ke$ha", "Kesha") is True
    assert artists_match("AC/DC", "ACDC") is True
    assert artists_match("T-Pain", "TPain") is True
    assert artists_match("A$AP Rocky", "ASAP Rocky") is True
    assert artists_match("The Beatles", "Beatles") is True


def test_artists_match_still_rejects_a_tribute_or_different_act():
    assert artists_match("Nirvana", "Nirvana Tribute Band") is False
    assert artists_match("Nirvana", "Kylesa - Topic") is False
    assert artists_match("Kesha", "Kesha Tribute Band") is False
    assert artists_match("Joan Jett & The Blackhearts", "Joan Jett Tribute") is False


JOAN_JETT_RECORD = {
    "id": 50,
    "title": "I Hate Myself for Loving You",
    "title_short": "I Hate Myself for Loving You",
    "title_version": "",
    "duration": 247,
    "explicit_lyrics": False,
    # Deezer spells the act with "and"; the CSV row uses "&".
    "artist": {"id": 51, "name": "Joan Jett and the Blackhearts"},
    "album": {"id": 52, "title": "Greatest Hits"},
}


def test_lookup_resolves_ampersand_artist_name(tmp_path):
    lookup = _single_track_lookup(tmp_path, JOAN_JETT_RECORD)
    metadata = lookup.lookup("Joan Jett & The Blackhearts", "I Hate Myself for Loving You")
    assert metadata is not None
    assert metadata.title == "I Hate Myself for Loving You"
    assert metadata.album == "Greatest Hits"
    assert metadata.duration == 247.0
    assert metadata.explicit is False


def test_lookup_resolves_stylised_artist_name(tmp_path):
    record = {
        "id": 60,
        "title": "Raising Hell (feat. Big Freedia)",
        "title_short": "Raising Hell",
        "title_version": "",
        "duration": 169,
        "explicit_lyrics": True,
        # Deezer stores the 2010s spelling; the CSV row says "Kesha".
        "artist": {"id": 61, "name": "Ke$ha"},
        "album": {"id": 62, "title": "High Road"},
    }
    lookup = _single_track_lookup(tmp_path, record, album_explicit=True)
    metadata = lookup.lookup("Kesha", "Raising Hell (feat. Big Freedia)")
    assert metadata is not None
    assert metadata.title == "Raising Hell (feat. Big Freedia)"
    assert metadata.album == "High Road"
    assert metadata.duration == 169.0
    assert metadata.explicit is True

def test_v2_poisoned_negative_for_ampersand_artist_is_requeried(tmp_path):
    import json

    from engine.enrich import CACHE_VERSION

    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                # Exactly the false miss the v2 rebuild cache held for this row.
                "version": 2,
                "tracks": {
                    "joan jett the blackhearts|i hate myself for loving you": {
                        "missing": True
                    }
                },
                "albums": {},
            }
        )
    )
    lookup = _single_track_lookup(tmp_path, JOAN_JETT_RECORD)
    metadata = lookup.lookup("Joan Jett & The Blackhearts", "I Hate Myself for Loving You")
    assert metadata is not None
    assert metadata.album == "Greatest Hits"
    assert metadata.duration == 247.0
    lookup.flush()
    cached = json.loads(cache.read_text())
    assert cached["version"] == CACHE_VERSION
    assert cached["tracks"]["joan jett the blackhearts|i hate myself for loving you"][
        "title"
    ] == "I Hate Myself for Loving You"

