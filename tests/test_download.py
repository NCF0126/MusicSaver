import contextlib
import types

import pytest

import engine.download as download
from engine.download import is_age_error, is_block_error, score_candidate
from engine.enrich import TrackMetadata
from engine.models import Track


def test_exact_match_beats_wrong_song():
    track = Track(title="A.D.H.D", artist="Kendrick Lamar")
    exact = {
        "title": "Kendrick Lamar - A.D.H.D (Official Audio)",
        "uploader": "Kendrick Lamar",
        "duration": 210,
    }
    wrong = {"title": "Some Other Song", "uploader": "Random Channel", "duration": 200}
    assert score_candidate(track, exact) > score_candidate(track, wrong)


def test_non_studio_upload_is_penalised():
    track = Track(title="A.D.H.D", artist="Kendrick Lamar")
    studio = {"title": "Kendrick Lamar - A.D.H.D", "uploader": "Kendrick Lamar", "duration": 210}
    cover = {"title": "A.D.H.D (cover)", "uploader": "Random", "duration": 210}
    assert score_candidate(track, studio) > score_candidate(track, cover)


def test_out_of_band_duration_is_rejected():
    track = Track(title="X", artist="Y")
    assert score_candidate(track, {"title": "X", "uploader": "Y", "duration": 10}) == 0.0
    assert score_candidate(track, {"title": "X", "uploader": "Y", "duration": 5000}) == 0.0
    assert score_candidate(track, {"title": "X", "uploader": "Y", "duration": 200}) > 0.0


def test_block_errors_are_recognised():
    assert is_block_error(RuntimeError("ERROR: The page needs to be reloaded."))
    assert is_block_error(RuntimeError("Sign in to confirm you're not a bot"))
    assert is_block_error(RuntimeError("HTTP Error 403: Forbidden"))
    assert is_block_error(RuntimeError("Too Many Requests"))
    assert not is_block_error(RuntimeError("No space left on device"))


def test_client_fallback_retries_then_succeeds():
    seen = []

    def attempt(client):
        seen.append(client)
        if client in ("default,-tv", "web_safari", "mweb", "android"):
            raise RuntimeError("ERROR: The page needs to be reloaded.")
        return "ok"

    assert download._with_client_fallback(attempt) == "ok"
    assert seen[-1] == "ios"


def test_client_fallback_rotates_once_then_retries():
    rotations = {"n": 0}
    seen = []

    class Rotator:
        def rotate(self):
            rotations["n"] += 1
            return True

    def attempt(client):
        seen.append(client)
        raise RuntimeError("ERROR: The page needs to be reloaded.")

    with contextlib.suppress(RuntimeError):
        download._with_client_fallback(attempt, rotator=Rotator())

    assert rotations["n"] == 1
    assert len(seen) == len(download.CLIENT_FALLBACKS) * 2


def test_client_fallback_does_not_swallow_real_errors():
    def attempt(client):
        raise RuntimeError("No space left on device")

    try:
        download._with_client_fallback(attempt)
    except RuntimeError as exc:
        assert "space" in str(exc)
    else:  # pragma: no cover - the assert above is the real check
        raise AssertionError("expected the real error to propagate")


def test_client_order_is_po_token_friendly():
    # "default" minus "tv" is the only set that clears the bot wall with the
    # bgutil PO-token provider; keep it first and keep the known-bad clients out.
    assert download.CLIENT_FALLBACKS == (
        "default,-tv",
        "web_safari",
        "mweb",
        "android",
        "ios",
    )
    assert download.CLIENT_FALLBACKS[0] == "default,-tv"
    # Bare default is bot-walled; "web" crashes inside yt-dlp.
    assert None not in download.CLIENT_FALLBACKS
    assert "web" not in download.CLIENT_FALLBACKS


# -- age gates: recognised, never rotated, fail fast ---------------------------


def test_age_errors_are_recognised():
    assert is_age_error(RuntimeError("ERROR: Sign in to confirm your age"))
    assert is_age_error(
        RuntimeError(
            "Sign in to confirm your age. This video may be inappropriate for some users."
        )
    )
    assert is_age_error(RuntimeError("ERROR: This video is age-restricted"))
    assert is_age_error(RuntimeError("This video is age restricted"))
    # Real block signals are not age gates (and vice versa).
    assert not is_age_error(RuntimeError("Sign in to confirm you're not a bot"))
    assert not is_age_error(RuntimeError("HTTP Error 403: Forbidden"))


def test_age_gate_is_not_classified_as_a_block_error():
    # Block errors trigger VPN rotation + the whole client chain. An age gate is
    # an account restriction: classifying it as a block is what burned 10
    # attempts and rotated the VPN on every age-restricted track.
    assert not is_block_error(RuntimeError("Sign in to confirm your age"))
    assert not is_block_error(RuntimeError("This video is age-restricted"))
    assert is_block_error(RuntimeError("Sign in to confirm you're not a bot"))


class _CountingRotator:
    def __init__(self):
        self.n = 0

    def rotate(self):
        self.n += 1
        return True


def test_age_error_does_not_rotate_and_fails_fast():
    seen = []
    rotator = _CountingRotator()

    def attempt(client):
        seen.append(client)
        raise RuntimeError("ERROR: Sign in to confirm your age")

    with pytest.raises(download.AgeRestrictedError) as excinfo:
        download._with_client_fallback(attempt, rotator=rotator)

    assert rotator.n == 0  # not an IP problem: never rotate
    assert seen == [download.CLIENT_FALLBACKS[0]]  # fail fast, do not walk the chain
    assert "age-restricted" in str(excinfo.value)  # actionable hint for the user


def test_age_error_retries_once_with_cookies_and_no_rotation():
    seen = []
    cookie_calls = []
    rotator = _CountingRotator()

    def attempt(client):
        seen.append(client)
        raise RuntimeError("Sign in to confirm your age")

    def cookie_attempt(client):
        cookie_calls.append(client)
        return "ok"

    result = download._with_client_fallback(
        attempt,
        rotator=rotator,
        cookies="firefox",
        cookie_fn=cookie_attempt,
    )

    assert result == "ok"
    assert rotator.n == 0
    assert seen == [download.CLIENT_FALLBACKS[0]]  # exactly one plain attempt
    assert cookie_calls == [download.CLIENT_FALLBACKS[0]]  # same client, retried


def test_age_error_with_persistent_gate_still_fails_fast():
    seen = []
    cookie_calls = []
    rotator = _CountingRotator()

    def attempt(client):
        seen.append(client)
        raise RuntimeError("Sign in to confirm your age")

    def cookie_attempt(client):
        cookie_calls.append(client)
        raise RuntimeError("Sign in to confirm your age")

    with pytest.raises(download.AgeRestrictedError):
        download._with_client_fallback(
            attempt,
            rotator=rotator,
            cookies="firefox",
            cookie_fn=cookie_attempt,
        )

    assert rotator.n == 0
    assert len(seen) == 1
    assert len(cookie_calls) == 1


# -- cookies: mapped into yt-dlp options ---------------------------------------


def test_base_opts_maps_browser_name_to_cookiesfrombrowser():
    opts = download._base_opts(None, "firefox")
    assert opts["cookiesfrombrowser"] == ("firefox",)
    assert "cookiefile" not in opts


def test_base_opts_maps_cookie_file_path_to_cookiefile(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n")

    for value in (path, str(path)):  # PathLike and plain path string
        opts = download._base_opts(None, value)
        assert opts["cookiefile"] == str(path)
        assert "cookiesfrombrowser" not in opts


def test_base_opts_has_no_cookie_keys_when_unset():
    opts = download._base_opts(None)
    assert "cookiesfrombrowser" not in opts
    assert "cookiefile" not in opts


# -- PO tokens: provider URL always passed, client order is token-friendly -----


def test_base_opts_always_passes_the_pot_provider():
    expected = {"base_url": [download.BGUTIL_BASE_URL]}
    for client in download.CLIENT_FALLBACKS + (None,):
        opts = download._base_opts(client)
        assert opts["extractor_args"]["youtubepot-bgutilhttp"] == expected

    opts = download._base_opts("default,-tv")
    # yt-dlp wants one client token per list entry; "default,-tv" in one
    # element is reported as an unsupported client and silently dropped.
    assert opts["extractor_args"]["youtube"]["player_client"] == ["default", "-tv"]
    # No client requested -> let yt-dlp pick its own, but still send the token URL.
    no_client = download._base_opts(None)
    assert "youtube" not in no_client["extractor_args"]
    assert "youtubepot-bgutilhttp" in no_client["extractor_args"]


def test_pot_provider_base_url_is_configurable(monkeypatch):
    monkeypatch.setattr(download, "BGUTIL_BASE_URL", "http://10.0.0.5:9999")
    opts = download._base_opts("default,-tv")
    assert opts["extractor_args"]["youtubepot-bgutilhttp"]["base_url"] == [
        "http://10.0.0.5:9999"
    ]


def _install_fake_ytdlp(monkeypatch, tmp_path, *, honour_cookies=True, output_name="abc.m4a"):
    """Patch yt-dlp with a recorder that age-gates every cookieless request."""
    state = {"opts": [], "extract": []}
    output = tmp_path / output_name

    def has_cookies(opts):
        return "cookiesfrombrowser" in opts or "cookiefile" in opts

    class FakeYouTubeDL:
        def __init__(self, opts):
            self.opts = dict(opts)
            state["opts"].append(self.opts)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=False):
            state["extract"].append((url, download))
            if not (honour_cookies and has_cookies(self.opts)):
                raise RuntimeError(
                    "ERROR: Sign in to confirm your age. "
                    "This video may be inappropriate for some users."
                )
            if download:
                output.write_bytes(b"fake-audio")
                return {"requested_downloads": [{"filepath": str(output)}]}
            return {
                "entries": [
                    {
                        "id": "abc",
                        "title": "Artist - Song",
                        "uploader": "Artist",
                        "duration": 210,
                        "webpage_url": "https://youtu.be/abc",
                    }
                ]
            }

    monkeypatch.setattr(download, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYouTubeDL))
    return state, output


def test_download_track_age_gate_fails_fast_without_cookies(monkeypatch, tmp_path):
    state, _ = _install_fake_ytdlp(monkeypatch, tmp_path, honour_cookies=False)
    rotator = _CountingRotator()

    with pytest.raises(download.AgeRestrictedError):
        download.download_track(
            Track(title="Song", artist="Artist"),
            tmp_path / "dest",
            rotator=rotator,
        )

    assert rotator.n == 0
    # One search attempt: no 5x2 client chain, no download attempt at all.
    assert len(state["extract"]) == 1
    assert state["extract"][0][1] is False


def test_download_track_retries_age_gate_with_cookies(monkeypatch, tmp_path):
    state, output = _install_fake_ytdlp(monkeypatch, tmp_path)
    rotator = _CountingRotator()

    path = download.download_track(
        Track(title="Song", artist="Artist"),
        tmp_path / "dest",
        rotator=rotator,
        cookies="firefox",
    )

    assert path == output
    assert path.is_file()
    assert rotator.n == 0
    # The age-gated retries really carry the cookie setting into yt-dlp opts.
    cookie_opts = [o for o in state["opts"] if "cookiesfrombrowser" in o]
    assert cookie_opts
    assert all(o["cookiesfrombrowser"] == ("firefox",) for o in cookie_opts)
    # ...and the first (cookieless) attempt explains why the retry was needed.
    assert any("cookiesfrombrowser" not in o for o in state["opts"])


def test_download_track_retries_age_gate_with_cookie_file(monkeypatch, tmp_path):
    state, output = _install_fake_ytdlp(monkeypatch, tmp_path)
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n")
    rotator = _CountingRotator()

    path = download.download_track(
        Track(title="Song", artist="Artist"),
        tmp_path / "dest",
        rotator=rotator,
        cookies=cookie_file,
    )

    assert path == output
    assert rotator.n == 0
    cookie_opts = [o for o in state["opts"] if "cookiefile" in o]
    assert cookie_opts
    assert all(o["cookiefile"] == str(cookie_file) for o in cookie_opts)


# -- catalogue truth: covers / wrong artists / duration / explicit -------------


def _catalogue(**overrides):
    values = {
        "title": "Come As You Are",
        "album": "Nevermind",
        "artist": "Nirvana",
        "explicit": False,
        "duration": 219.0,
    }
    values.update(overrides)
    return TrackMetadata(**values)


def _use_candidates(monkeypatch, candidates):
    monkeypatch.setattr(
        download, "search_candidates", lambda *args, **kwargs: [dict(c) for c in candidates]
    )


def _music_candidate(**overrides):
    values = {
        "id": "abc",
        "title": "Nirvana - Come As You Are",
        "uploader": "Nirvana - Topic",
        "duration": 219,
        "music": True,
        "artist": "Nirvana",
        "url": "https://music.youtube.com/watch?v=abc",
    }
    values.update(overrides)
    return values


def test_kylesa_cover_on_topic_channel_is_rejected(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana")
    kylesa = _music_candidate(
        id="kylesa",
        title="Come As You Are",
        uploader="Kylesa - Topic",
        artist="Kylesa",
        duration=215,
    )
    _use_candidates(monkeypatch, [kylesa])
    # A Topic channel is not proof of the artist: cover act -> no candidate.
    assert download.best_candidate(track, catalogue=_catalogue()) is None


def test_kylesa_cover_never_beats_the_studio_recording(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana")
    kylesa = _music_candidate(
        id="kylesa", title="Come As You Are", uploader="Kylesa - Topic", artist="Kylesa"
    )
    studio = _music_candidate(id="studio")
    _use_candidates(monkeypatch, [kylesa, studio])
    best = download.best_candidate(track, catalogue=_catalogue())
    assert best is not None
    assert best["id"] == "studio"


def test_tiffany_cover_on_topic_channel_is_rejected(monkeypatch):
    track = Track(title="Edge of Seventeen", artist="Stevie Nicks")
    tiffany = _music_candidate(
        id="tiffany",
        title="Edge of Seventeen",
        uploader="Tiffany - Topic",
        artist="Tiffany",
        duration=320,
    )
    _use_candidates(monkeypatch, [tiffany])
    catalogue = _catalogue(
        title="Edge of Seventeen", artist="Stevie Nicks", duration=329.0
    )
    assert download.best_candidate(track, catalogue=catalogue) is None


def test_artist_prefix_in_title_is_checked_too(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana")
    cover = _music_candidate(
        id="cover",
        title="Kylesa - Come As You Are",
        uploader="Some Random Channel",
        artist="",
        duration=219,
    )
    _use_candidates(monkeypatch, [cover])
    assert download.best_candidate(track, catalogue=_catalogue()) is None


def test_catalogue_duration_rejects_the_5174s_alive_upload(monkeypatch):
    track = Track(title="Alive", artist="Daft Punk")
    catalogue = _catalogue(title="Alive", artist="Daft Punk", duration=316.0)
    full_album = _music_candidate(
        id="full",
        title="Daft Punk - Alive (Full Album)",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=5174,
    )
    _use_candidates(monkeypatch, [full_album])
    assert download.best_candidate(track, catalogue=catalogue) is None

    short = _music_candidate(
        id="short",
        title="Daft Punk - Alive",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=316,
    )
    _use_candidates(monkeypatch, [full_album, short])
    best = download.best_candidate(track, catalogue=catalogue)
    assert best is not None
    assert best["id"] == "short"


def test_duration_window_boundary_on_candidates(monkeypatch):
    track = Track(title="Alive", artist="Daft Punk")
    catalogue = _catalogue(title="Alive", artist="Daft Punk", duration=316.0)
    # max(10 s, 4% of 316 s) = 12.64 s.
    at_boundary = _music_candidate(
        id="edge",
        title="Daft Punk - Alive",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=328.64,
    )
    _use_candidates(monkeypatch, [at_boundary])
    assert download.best_candidate(track, catalogue=catalogue) is not None

    outside = _music_candidate(
        id="out",
        title="Daft Punk - Alive",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=328.65,
    )
    _use_candidates(monkeypatch, [outside])
    assert download.best_candidate(track, catalogue=catalogue) is None


def test_clean_upload_is_rejected_when_the_catalogue_release_is_explicit(monkeypatch):
    track = Track(title="Gin and Juice", artist="Snoop Dogg")
    catalogue = _catalogue(
        title="Gin and Juice", artist="Snoop Dogg", explicit=True, duration=210.0
    )
    clean = _music_candidate(
        id="clean",
        title="Snoop Dogg - Gin and Juice (Clean)",
        artist="Snoop Dogg",
        duration=210,
    )
    dirty = _music_candidate(
        id="dirty",
        title="Snoop Dogg - Gin and Juice (Explicit)",
        artist="Snoop Dogg",
        duration=210,
    )
    _use_candidates(monkeypatch, [clean, dirty])
    best = download.best_candidate(track, catalogue=catalogue)
    assert best is not None
    assert best["id"] == "dirty"

    # Only a clean edit exists -> unresolved is better than silently clean.
    _use_candidates(monkeypatch, [clean])
    assert download.best_candidate(track, catalogue=catalogue) is None


def test_explicit_request_from_the_track_is_honoured_without_catalogue(monkeypatch):
    track = Track(title="Gin and Juice", artist="Snoop Dogg", explicit=True)
    clean = _music_candidate(
        id="clean", title="Snoop Dogg - Gin and Juice (Clean)", artist="Snoop Dogg"
    )
    _use_candidates(monkeypatch, [clean])
    assert download.best_candidate(track) is None


def test_non_studio_exception_when_the_requested_title_names_a_cover():
    track = Track(title="A.D.H.D (Cover)", artist="Kendrick Lamar")
    candidate = {
        "title": "Kendrick Lamar - A.D.H.D (Cover)",
        "uploader": "Kendrick Lamar - Topic",
        "duration": 210,
    }
    assert score_candidate(track, candidate) > 0.0

    # ...but a cover is still rejected for a request that wants the record.
    studio_request = Track(title="A.D.H.D", artist="Kendrick Lamar")
    assert score_candidate(studio_request, candidate) == 0.0


def test_music_search_age_gate_aborts_search_candidates(monkeypatch, tmp_path):
    """The YouTube Music age gate must abort before the YouTube fallback search."""
    state, _ = _install_fake_ytdlp(monkeypatch, tmp_path, honour_cookies=False)
    with pytest.raises(download.AgeRestrictedError):
        download.search_candidates(Track(title="Song", artist="Artist"))
    assert len(state["extract"]) == 1
    assert state["extract"][0][0].startswith("https://music.youtube.com/search")


def test_download_track_info_reports_source_kind(monkeypatch, tmp_path):
    track = Track(title="Come As You Are", artist="Nirvana")
    catalogue = _catalogue()
    _use_candidates(monkeypatch, [_music_candidate(id="studio", music=True)])

    output = tmp_path / "studio.m4a"

    def fake_download(cand, dest_dir, timeout, client, cookies=None):
        output.write_bytes(b"fake-audio")
        return output

    monkeypatch.setattr(download, "_download_candidate", fake_download)
    info = download.download_track_info(track, tmp_path / "dest", catalogue=catalogue)
    assert info is not None
    assert info["path"] == output
    assert info["source_kind"] == "official_audio"

    # The stable path-only API still works through the same code path.
    path = download.download_track(track, tmp_path / "dest", catalogue=catalogue)
    assert path == output


# -- no audio-only format: a candidate failure, never a track failure ---------


def test_download_candidate_reports_missing_audio_format_as_candidate_error(
    monkeypatch, tmp_path
):
    class FakeYouTubeDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=False):
            raise RuntimeError(
                "ERROR: Requested format is not available. Use --list-formats"
            )

    monkeypatch.setattr(download, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYouTubeDL))
    with pytest.raises(download.NoAudioFormatError):
        download._download_candidate(
            {"id": "abc", "url": "https://youtu.be/abc"},
            tmp_path,
            10,
            "default,-tv",
        )


def test_candidate_without_audio_formats_falls_through_to_the_next(monkeypatch, tmp_path):
    track = Track(title="Song", artist="Artist")
    video_only = _music_candidate(
        id="video-only",
        title="Artist - Song",
        uploader="Artist - Topic",
        artist="Artist",
        duration=210,
    )
    audio = _music_candidate(
        id="audio",
        title="Artist - Song",
        uploader="Artist - Topic",
        artist="Artist",
        duration=210,
    )
    _use_candidates(monkeypatch, [video_only, audio])

    output = tmp_path / "audio.m4a"
    attempted = []

    def fake_download(cand, dest_dir, timeout, client, cookies=None):
        attempted.append(cand["id"])
        if cand["id"] == "video-only":
            raise download.NoAudioFormatError("Requested format is not available")
        output.write_bytes(b"fake-audio")
        return output

    monkeypatch.setattr(download, "_download_candidate", fake_download)
    info = download.download_track_info(track, tmp_path / "dest")

    assert info is not None
    assert info["candidate"]["id"] == "audio"
    assert info["path"] == output
    # The video-only candidate costs exactly one attempt (no client chain burn)
    # and the next candidate is tried instead of failing the whole track.
    assert attempted == ["video-only", "audio"]


def test_live_upload_is_not_the_studio_recording(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana")
    live = _music_candidate(
        id="live",
        title="Come As You Are (Live)",
        uploader="Nirvana",
        artist="Nirvana",
        duration=215,
    )
    # Duration is close (215 vs 218) but it is a different recording.
    _use_candidates(monkeypatch, [live])
    assert download.best_candidate(track, catalogue=_catalogue(duration=218.0)) is None


def test_live_upload_is_accepted_when_the_title_requests_it(monkeypatch):
    track = Track(title="Come As You Are (Live)", artist="Nirvana")
    live = _music_candidate(
        id="live",
        title="Come As You Are (Live)",
        uploader="Nirvana",
        artist="Nirvana",
        duration=262,
    )
    _use_candidates(monkeypatch, [live])
    best = download.best_candidate(
        track, catalogue=_catalogue(title="Come As You Are (Live)", duration=262.0)
    )
    assert best is not None
    assert best["id"] == "live"


def test_requested_remix_does_not_accept_the_plain_studio_take(monkeypatch):
    track = Track(title="Around the World (I:Cube Remix)", artist="Daft Punk")
    studio = _music_candidate(
        id="studio",
        title="Daft Punk - Around the World",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=429,
    )
    remix = _music_candidate(
        id="remix",
        title="Daft Punk - Around the World (I:Cube Remix)",
        uploader="Daft Punk - Topic",
        artist="Daft Punk",
        duration=378,
    )
    catalogue = _catalogue(
        title="Around the World (I:Cube Remix)", artist="Daft Punk", duration=378.0
    )
    _use_candidates(monkeypatch, [studio, remix])
    best = download.best_candidate(track, catalogue=catalogue)
    assert best is not None
    assert best["id"] == "remix"


def test_official_video_wins_over_user_rips_and_live_uploads(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana", album="Nevermind")
    lyrics = _music_candidate(
        id="lyrics",
        title="Nirvana - Come As You Are (Lyrics)",
        uploader="7clouds Rock",
        artist=None,
        duration=219,
    )
    live = _music_candidate(
        id="live",
        title="Nirvana - Come As You Are (Live)",
        uploader="Nirvana",
        artist="Nirvana",
        duration=215,
    )
    official = _music_candidate(
        id="official",
        title="Nirvana - Come As You Are (Official Music Video)",
        uploader="Nirvana",
        artist=None,
        duration=225,
        music=False,
    )
    _use_candidates(monkeypatch, [lyrics, live, official])
    best = download.best_candidate(track, catalogue=_catalogue(duration=218.0))
    assert best is not None
    assert best["id"] == "official"
    assert download._candidate_source_kind(track, best) == "official_video"


def test_user_lyrics_rip_is_rejected_when_the_catalogue_has_the_record(monkeypatch):
    track = Track(title="Come As You Are", artist="Nirvana")
    lyrics = _music_candidate(
        id="lyrics",
        title="Nirvana - Come As You Are (Lyrics)",
        uploader="7clouds Rock",
        artist=None,
        duration=219,
    )
    _use_candidates(monkeypatch, [lyrics])
    # Only an unofficial lyrics video exists: unresolved, not a video rip.
    assert download.best_candidate(track, catalogue=_catalogue(duration=218.0)) is None
    # Without catalogue truth the best-effort behaviour is preserved.
    assert download.best_candidate(track) is not None


def test_studio_nevermind_recording_beats_the_live_cut(monkeypatch):
    """Exact audit case: the live MTV take must not win the Nevermind studio row."""
    track = Track(title="Come As You Are", artist="Nirvana", album="Nevermind")
    live = _music_candidate(
        id="live",
        title="Nirvana - Come As You Are (Live)",
        uploader="Nirvana",
        artist="Nirvana",
        duration=215,
        album="MTV Unplugged in New York",
    )
    studio = _music_candidate(
        id="studio",
        title="Nirvana - Come As You Are",
        uploader="Nirvana - Topic",
        artist="Nirvana",
        duration=219,
        album="Nevermind",
    )
    _use_candidates(monkeypatch, [live, studio])
    catalogue = _catalogue()
    assert download.score_candidate(track, live, catalogue) == 0.0
    best = download.best_candidate(track, catalogue=catalogue)
    assert best is not None
    assert best["id"] == "studio"
    assert best["duration"] == 219
    assert best["score"] >= download.MIN_SCORE


def test_a_song_named_live_is_not_a_live_version(monkeypatch):
    track = Track(title="Live Forever", artist="Oasis")
    studio = _music_candidate(
        id="lf",
        title="Oasis - Live Forever (Official Video)",
        uploader="Oasis",
        artist="Oasis",
        duration=276,
        music=False,
    )
    _use_candidates(monkeypatch, [studio])
    best = download.best_candidate(track)
    assert best is not None
    assert best["id"] == "lf"

    # A genuinely live upload of the same song is still rejected.
    live = _music_candidate(
        id="lf-live",
        title="Oasis - Live Forever (Live at Knebworth)",
        uploader="Oasis",
        artist="Oasis",
        duration=290,
        music=False,
    )
    _use_candidates(monkeypatch, [live])
    assert download.best_candidate(track) is None


def test_user_upload_veto_applies_unless_retry_mode():
    """A matching user upload is rejected in strict mode, accepted in retry mode."""
    track = Track(title="Song", artist="Artist")
    catalogue = _catalogue(title="Song", album="Album", artist="Artist", duration=200.0)
    candidate = {
        "id": "abc123",
        "title": "Artist - Song",
        "uploader": "random uploader",
        "duration": 200,
        "music": False,
    }
    assert score_candidate(track, candidate, catalogue) == 0.0
    assert score_candidate(track, candidate, catalogue, allow_user_uploads=True) > 0.0
