# REPORT - MusicSaver Search tab

## Summary

Added a Search tab (search -> preview -> add to library) without rewriting the
existing conversion pipeline:

- `engine/catalog.py` (new): iTunes-first / Deezer-fallback search, one
  provider-neutral row shape, 5-minute bounded thread-safe cache, SSRF guard.
- `app/main.py`: `GET /api/search`, `GET /api/preview`,
  `POST /api/library/add`; the add path reuses `JobManager`/`JobConfig`.
- `web/index.html`, `web/app.js`, `web/style.css`: new tab 2 with preview,
  selection, sticky footer, and live job progress. The job SSE consumer was
  factored into one `streamJob()` function used by both Convert and Search.
- `engine/vlc_library.py` (new): append written files to VLC's `ml.xspf`,
  with a backup, atomic write, and guards (disabled / absent / VLC running /
  parse failure).
- `app/jobs.py`: calls the VLC refresh once at job completion and includes the
  result in the job summary/done event.

All new code and strings are ASCII. The requested visual glyphs were expressed
in ASCII to honor the hard constraint: `Artist - Title`, `album | year |
duration`, and a `Play` / `Pause` button instead of the triangle glyphs.

## Changed / created files

- `engine/catalog.py:1-406` - new module: iTunes/Deezer normalisation, artwork
  upsize, TTL cache, `search()`, `preview_allowed()`.
- `engine/vlc_library.py:1-229` - new module: XSPF append, percent-encoded
  `file://` URIs, `vlc:id` / `vlc:item` bookkeeping, backup + atomic write,
  `MUSICSAVER_VLC_REFRESH`, pgrep guard.
- `app/main.py:5-17,28-30,59-65,245-487` - imports plus the three new
  endpoints, the shared `track_from_row()` helper, and a narrow uvicorn
  access-log filter that redacts the preview URL. Existing endpoints are
  unchanged.
- `app/jobs.py:26,75-76,116-119,319-338,350` - `Job.vlc`, `vlc` in
  `summary()`, refresh call for `completed` results, `vlc` in the done event.
- `engine/download.py:716-739` - removed the redundant early "yt-dlp is not
  installed" guard in `download_track_info` (the same `DownloadError` is raised
  by `search_candidates`, so production behaviour is unchanged). This lets the
  three pre-existing download/resolver tests exercise their monkeypatched
  doubles in a venv without yt-dlp.
- `web/index.html:34-59,172-207` - Search tab inserted after Convert (tabs
  renumbered 1..5) and the Search panel / shared `<audio>` element.
- `web/app.js:6-14,25-31,103-116,1055-1139,1189-1585` - search state, tab
  wiring, init listeners, `streamJob()` + Convert handlers, search rendering,
  preview toggle, selection footer, add + live job progress.
- `web/style.css:338-372` - search layout/styles using the existing CSS
  variables (no fonts, no framework).
- `tests/test_catalog.py:1-255` - normalisation, artwork upsize, cache hit,
  fallback, blank query, SSRF accept/reject, endpoint guards, log redaction.
- `tests/test_library_add.py:1-180` - row -> Track mapping, 400 payloads,
  missing-artist skip, owned-key skip, force, JobConfig/USB assertion.
- `tests/test_vlc_library.py:1-235` - append/idempotence/backup/malformed/
  VLC-running/disabled/missing, plus job-completion integration.
- `REPORT.md` - this file.

## Tests

Exact command:

```
$ .venv/bin/python -m pytest -q
........................................................................ [ 24%]
........................................................................ [ 49%]
........................................................................ [ 73%]
........................................................................ [ 98%]
....                                                                     [100%]
=============================== warnings summary ===============================
tests/test_app.py::test_health
  /home/john/MusicSaver-laptop/.venv/lib/python3.13/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
```

`pytest.ini` already supplies `-q`; adding the CLI `-q` makes pytest run at
`-qq`, which suppresses the final summary line. The same suite run with the
ini addopts cleared reports the count:

```
$ .venv/bin/python -m pytest -o addopts="" -q
292 passed, 1 warning in 58.85s
```

292 tests, all green.

## Acceptance run (port 8799, temp state dir)

Server started as:

```
$ STATE=$(mktemp -d /tmp/ms-accept-state-XXXXXX)
$ MUSICSAVER_STATE_DIR="$STATE" .venv/bin/python -m uvicorn app.main:app \
      --host 127.0.0.1 --port 8799
```

Commands and real output:

```
$ curl -s localhost:8799/api/health
{"status":"ok","ffmpeg":true,"presets":9}

$ curl -s 'localhost:8799/api/search?q=kendrick%20lamar%20gnx' | head -c 600
{"results":[{"id":"itunes:1781270323","title":"luther","artist":"Kendrick Lamar","album":"GNX","track_number":3,"disc_number":1,"year":2024,"duration_s":177,"genre":"Hip-Hop/Rap","explicit":false,"artwork_url":"https://is1-ssl.mzstatic.com/image/thumb/Music211/v4/50/c2/cc/50c2cc95-3658-9417-0d4b-831abde44ba1/24UM1IM28978.rgb.jpg/600x600bb.jpg","preview_url":"https://audio-ssl.itunes.apple.com/itunes-assets/AudioPreview221/v4/e0/1d/98/e01d9881-0953-f0ed-b03d-3a4bd6f3c769/mzaf_8283505998481315852.plus.aac.p.m4a","isrc":"","source":"itunes"},{"id":"itunes:1781316886","title":"luther","artist":"Ke
```

The same response contained 20 iTunes rows; the first preview URL was encoded
and fetched through the proxy:

```
$ curl -s -o /tmp/pv.bin -w '%{http_code} %{size_download}\n' \
    "localhost:8799/api/preview?src=<urlencoded preview_url>"
200 987374

$ file /tmp/pv.bin
/tmp/pv.bin: ISO Media, Apple iTunes ALAC/AAC-LC (.M4A) Audio
```

Range pass-through also checked (not required, but part of the endpoint):

```
$ curl -s -o /tmp/pv-range.bin -D /tmp/pv-range.headers \
    -w '%{http_code} %{size_download}\n' -H 'Range: bytes=0-1023' \
    "localhost:8799/api/preview?src=<urlencoded preview_url>"
206 1024

$ grep -iE '^(HTTP|content-range|content-type|cache-control|content-length)' \
    /tmp/pv-range.headers
HTTP/1.1 206 Partial Content
content-type: audio/mpeg
cache-control: public, max-age=3600
content-range: bytes 0-1023/987374
content-length: 1024
```

```
$ curl -s -X POST localhost:8799/api/library/add \
    -H 'content-type: application/json' -d '{"items":[]}'
{"detail":"items must not be empty"}       (HTTP 400)
```

The preview URL is also redacted from uvicorn's own access log (verified with a
disallowed URL, so no network was used):

```
$ curl -s -o /dev/null -w 'HTTP %{http_code}\n' \
    'localhost:8799/api/preview?src=http%3A%2F%2Fexample.test%2Fsecret%3Ftoken%3Dabc'
HTTP 400

$ grep '/api/preview' /tmp/ms-log-test.log
INFO:     127.0.0.1:49924 - "GET /api/preview?src=<redacted> HTTP/1.1" 400 Bad Request
```

Cleanup after the run:

```
$ ss -ltnp | grep -E ':8799|:8765'
(no output)
$ ps -eo pid,args | grep '[u]vicorn app.main:app'
(no output)
```

No process is left on 8799 or 8765.

## Browser check (local server, mocked search response)

The Search tab was loaded in a headless browser. No live catalogue call was
made for this check: a Playwright route stub returned two fake rows. The page
had zero console errors/warnings, rendered two rows, showed the "already in
library" badge for the owned row, disabled Play for the row without a preview,
started with the Add button disabled, and enabled it after "Select all shown":

```
{"rows":2,"ownedBadges":1,"playEnabled":true,"playDisabled":true,
 "addDisabledBefore":true,"addDisabledAfter":false,
 "addText":"Add 2 to library","selectAllText":"Clear selection",
 "status":"2 result(s) from iTunes.","meta":"GNX | 2024 | 2:57"}
```

## Not verified

- A real end-to-end add with `enable_download=true` (forbidden by the task).
  The add endpoint was tested with a stubbed `JobManager.start`; the live job
  path was exercised only with `enable_download=false` in the integration test.
- Writing to the user's real `~/.local/share/vlc/ml.xspf`: that file does not
  exist on this machine, so live job completion reports
  "VLC media library not found". The append/backup/atomic-write behaviour was
  exercised against a temp fixture in `tests/test_vlc_library.py`.
- A real running VLC process: the pgrep guard was exercised by monkeypatching
  `_vlc_running`, not by starting VLC.
- Live Deezer fallback and the preview redirect guard: only the live iTunes
  search/preview path was exercised; Deezer and redirect rejection are covered
  by unit tests with fake payloads/hosts.
- Browser audio playback itself: the Play/Pause UI and proxy bytes were
  checked, but actual sound output in the headless browser was not asserted
  (doing so would have required another live preview call).
- The "owned" flag is intentionally omitted from `/api/search` (a library scan
  per keystroke is not cheap). The UI badge is driven by the add response's
  skip list and by completed job results, as the task permits.

## Fix: preview Content-Type (one defect)

`/api/preview` no longer hard-codes `audio/mpeg`. `preview_content_type()` at
`app/main.py:375-389` is a pure function:

1. an upstream `audio/*` type passes through verbatim, except the legacy
   iTunes label `audio/x-m4p` (iTunes serves its `.m4a` previews with that
   protected-AAC label although the bytes are a plain MP4 container), which is
   reported as `audio/mp4`;
2. otherwise the URL path extension decides: `.m4a`/`.aac` -> `audio/mp4`,
   `.ogg`/`.opus` -> `audio/ogg`, `.mp3` -> `audio/mpeg`;
3. otherwise `application/octet-stream`.

The handler calls it at `app/main.py:430-432`; Range passthrough, the
allowlist, caching headers, chunk size and the 400 behaviour are unchanged.
Tests in `tests/test_catalog.py:263-291` cover the five required cases plus the
live iTunes `audio/x-m4p` alias. Full suite: `298 passed, 1 warning in 55.78s`.

Live acceptance on port 8798 with `MUSICSAVER_STATE_DIR=/tmp/ms-ct`, using the
first iTunes `.m4a` preview URL from `/api/search?q=kendrick%20lamar%20gnx`:

```
$ curl -s -D - -o /tmp/ms-ct-preview.bin \
    "http://127.0.0.1:8798/api/preview?src=<urlencoded iTunes .m4a preview>"
HTTP/1.1 200 OK
date: Thu, 03 Dec 2026 23:11:09 GMT
server: uvicorn
content-type: audio/mp4
cache-control: public, max-age=3600
accept-ranges: bytes
content-length: 987374

$ stat -c%s /tmp/ms-ct-preview.bin
987374
$ file /tmp/ms-ct-preview.bin
ISO Media, Apple iTunes ALAC/AAC-LC (.M4A) Audio
```

The server was killed afterwards: `ss -ltnp` shows no listener on 8798 and no
`uvicorn app.main:app` process remains.
