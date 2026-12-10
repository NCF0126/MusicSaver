"""Catalogue search tests: normalisation, artwork, cache, SSRF guard.

No test reaches the network: the iTunes/Deezer payloads below are captured
shapes, and the fetch function is replaced where a search is exercised.
"""

from engine import catalog
from app.main import preview_content_type


ITUNES_PAYLOAD = {
    "resultCount": 1,
    "results": [
        {
            "wrapperType": "track",
            "kind": "song",
            "artistId": 368183298,
            "collectionId": 1779874703,
            "trackId": 1779874708,
            "artistName": "Kendrick Lamar",
            "collectionName": "GNX",
            "trackName": "wacced out murals",
            "trackNumber": 1,
            "discNumber": 1,
            "releaseDate": "2024-11-22T08:00:00Z",
            "trackTimeMillis": 206000,
            "primaryGenreName": "Hip-Hop/Rap",
            "collectionExplicitness": "explicit",
            "trackExplicitness": "explicit",
            "artworkUrl100": (
                "https://is1-ssl.mzstatic.com/image/thumb/Music221/v4/ab/cd/"
                "100x100bb.jpg"
            ),
            "previewUrl": (
                "https://audio-ssl.itunes.apple.com/audio/preview/abc.m4a"
            ),
            "isrc": "USUM72412345",
        }
    ],
}

DEEZER_PAYLOAD = {
    "data": [
        {
            "id": 3135556,
            "readable": True,
            "title": "wacced out murals",
            "title_short": "wacced out murals",
            "duration": 206,
            "explicit_lyrics": True,
            "preview": "https://cdns-preview-1.dzcdn.net/stream/abc-128.mp3",
            "isrc": "USUM72412345",
            "artist": {"id": 525046, "name": "Kendrick Lamar"},
            "album": {
                "id": 987654,
                "title": "GNX",
                "cover_xl": (
                    "https://cdn-images.dzcdn.net/images/cover/ab/cd/"
                    "1000x1000-000000-80-0-0.jpg"
                ),
                "track_position": 1,
                "disk_number": 1,
                "release_date": "2024-11-22",
            },
        }
    ]
}

ROW_KEYS = {
    "id",
    "title",
    "artist",
    "album",
    "track_number",
    "disc_number",
    "year",
    "duration_s",
    "genre",
    "explicit",
    "artwork_url",
    "preview_url",
    "isrc",
    "source",
}


def test_normalize_itunes_row_and_artwork_upsize():
    rows = catalog.normalize_itunes(ITUNES_PAYLOAD)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == ROW_KEYS
    assert row["id"] == "itunes:1779874708"
    assert row["title"] == "wacced out murals"
    assert row["artist"] == "Kendrick Lamar"
    assert row["album"] == "GNX"
    assert row["track_number"] == 1
    assert row["disc_number"] == 1
    assert row["year"] == 2024
    assert row["duration_s"] == 206
    assert row["genre"] == "Hip-Hop/Rap"
    assert row["explicit"] is True
    assert row["source"] == "itunes"
    assert row["isrc"] == "USUM72412345"
    assert row["preview_url"].startswith("https://audio-ssl.itunes.apple.com/")
    # The 100 px thumbnail is rewritten to the 600 px one.
    assert "100x100bb" not in row["artwork_url"]
    assert row["artwork_url"].endswith("600x600bb.jpg")


def test_normalize_deezer_row_into_the_same_shape():
    rows = catalog.normalize_deezer(DEEZER_PAYLOAD)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == ROW_KEYS
    assert row["id"] == "deezer:3135556"
    assert row["title"] == "wacced out murals"
    assert row["artist"] == "Kendrick Lamar"
    assert row["album"] == "GNX"
    assert row["track_number"] == 1
    assert row["disc_number"] == 1
    assert row["year"] == 2024
    assert row["duration_s"] == 206
    assert row["explicit"] is True
    assert row["preview_url"] == "https://cdns-preview-1.dzcdn.net/stream/abc-128.mp3"
    assert row["source"] == "deezer"


def test_rows_missing_title_or_artist_are_dropped():
    payload = {
        "results": [
            {"trackName": "", "artistName": "Someone"},
            {"trackName": "A Song", "artistName": ""},
            {"trackName": "Good", "artistName": "Artist", "trackId": 1},
        ]
    }
    rows = catalog.normalize_itunes(payload)
    assert [row["title"] for row in rows] == ["Good"]


def test_cache_hit_avoids_a_second_fetch(monkeypatch):
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return ITUNES_PAYLOAD

    monkeypatch.setattr(catalog, "_fetch_json", fake_fetch)
    catalog.clear_cache()

    first = catalog.search("Kendrick Lamar GNX", limit=5)
    second = catalog.search("  kendrick   lamar gnx ", limit=5)

    assert first["cached"] is False
    assert second["cached"] is True
    assert first["results"] == second["results"]
    assert len(calls) == 1
    assert first["sources"]["itunes"] == 1


def test_deezer_is_the_fallback_when_itunes_is_empty(monkeypatch):
    def fake_fetch(url):
        if "itunes.apple.com" in url:
            return {"resultCount": 0, "results": []}
        return DEEZER_PAYLOAD

    monkeypatch.setattr(catalog, "_fetch_json", fake_fetch)
    catalog.clear_cache()

    body = catalog.search("Kendrick Lamar GNX", limit=10)
    assert body["sources"]["itunes"] == 0
    assert body["sources"]["deezer"] == 1
    assert [row["source"] for row in body["results"]] == ["deezer"]


def test_deezer_is_the_fallback_when_itunes_errors(monkeypatch):
    def fake_fetch(url):
        if "itunes.apple.com" in url:
            raise OSError("network down")
        return DEEZER_PAYLOAD

    monkeypatch.setattr(catalog, "_fetch_json", fake_fetch)
    catalog.clear_cache()

    body = catalog.search("something else", limit=10)
    assert body["sources"]["itunes"] == 0
    assert body["sources"]["itunes_error"] == "OSError"
    assert body["sources"]["deezer"] == 1


def test_blank_query_makes_no_request(monkeypatch):
    def fake_fetch(url):  # pragma: no cover - must not be called
        raise AssertionError("network must not be touched for a blank query")

    monkeypatch.setattr(catalog, "_fetch_json", fake_fetch)
    catalog.clear_cache()
    assert catalog.search("   ") == {"results": [], "sources": {}, "cached": False}


def test_preview_allowed_accepts_catalogue_and_cdn_hosts():
    allowed = [
        "https://audio-ssl.itunes.apple.com/audio/preview/abc.m4a",
        "https://itunes.apple.com/search?term=x",
        "https://is1-ssl.mzstatic.com/image/thumb/abc/600x600bb.jpg",
        "https://api.deezer.com/track/1",
        "https://cdns-preview-1.dzcdn.net/stream/abc-128.mp3",
    ]
    for url in allowed:
        assert catalog.preview_allowed(url) is True, url


def test_preview_allowed_rejects_ssrf_tricks():
    rejected = [
        "",
        "not a url",
        "ftp://itunes.apple.com/audio/preview/abc.m4a",
        "http://audio-ssl.itunes.apple.com/audio/preview/abc.m4a",
        # A trusted name buried inside an attacker-controlled host.
        "https://evil.itunes.apple.com.attacker.tld/audio/preview/abc.m4a",
        "https://itunes.apple.com.evil.tld/audio/preview/abc.m4a",
        # Userinfo tricks: the real host is what follows the @.
        "https://itunes.apple.com@evil.tld/audio/preview/abc.m4a",
        "https://user:pass@itunes.apple.com/audio/preview/abc.m4a",
        # The trusted name only in the path/query, not the host.
        "https://evil.tld/?next=https://itunes.apple.com/x",
        "https://evil.tld/itunes.apple.com/x",
    ]
    for url in rejected:
        assert catalog.preview_allowed(url) is False, url


def test_search_endpoint_rejects_an_empty_query(client):
    assert client.get("/api/search", params={"q": "   "}).status_code == 400


def test_preview_endpoint_rejects_a_disallowed_url(client):
    resp = client.get("/api/preview", params={"src": "http://itunes.apple.com/x"})
    assert resp.status_code == 400


def test_preview_url_is_redacted_from_access_logs():
    import logging

    from app.main import _PreviewAccessLogFilter

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "", None, None
    )
    record.args = (
        "127.0.0.1:1234",
        "GET",
        "/api/preview?src=https%3A%2F%2Fexample.test%2Fsecret%3Ftoken%3Dabc",
        "1.1",
        200,
    )
    assert _PreviewAccessLogFilter().filter(record) is True
    assert record.args[2] == "/api/preview?src=<redacted>"


M4A_URL = "https://audio-ssl.itunes.apple.com/audio/preview/abc.m4a"
MP3_URL = "https://cdns-preview-1.dzcdn.net/stream/abc-128.mp3"


def test_preview_content_type_passes_through_an_upstream_audio_type():
    assert preview_content_type("audio/x-m4a", M4A_URL) == "audio/x-m4a"


def test_preview_content_type_uses_m4a_extension_without_upstream_type():
    assert preview_content_type("", M4A_URL) == "audio/mp4"


def test_preview_content_type_uses_mp3_extension_without_upstream_type():
    assert preview_content_type("", MP3_URL) == "audio/mpeg"


def test_preview_content_type_falls_back_for_an_unknown_extension():
    assert (
        preview_content_type("", "https://audio-ssl.itunes.apple.com/audio/preview/abc")
        == "application/octet-stream"
    )


def test_preview_content_type_rejects_a_non_audio_upstream_type():
    # A CDN error page must not be served as the preview's Content-Type;
    # the m4a URL extension wins instead.
    assert preview_content_type("text/html", M4A_URL) == "audio/mp4"


def test_preview_content_type_corrects_the_legacy_itunes_label():
    # iTunes labels an .m4a preview "audio/x-m4p"; the bytes are plain AAC in
    # an MP4 container, so the response must say audio/mp4.
    assert preview_content_type("audio/x-m4p", M4A_URL) == "audio/mp4"
