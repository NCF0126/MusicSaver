"""MusicSaver FastAPI application: CSV -> car-ready, tagged audio."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

# Make `engine` importable when launched from the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine import audio_quality, catalog, library, owned  # noqa: E402
from engine.importer import CSVFormatError  # noqa: E402
from engine.models import Track  # noqa: E402
from engine.presets import DEFAULT_PRESET_ID, Preset, get_preset, list_presets  # noqa: E402
from engine.transcoder import check_ffmpeg  # noqa: E402
from engine.curate import (  # noqa: E402
    CurationError,
    build_manifest,
    compute_remaining,
    filter_tracks,
    load_config,
    load_playlist,
    strip_bloat,
)
from engine.enrich import (  # noqa: E402
    MetadataLookup,
    default_cache_path,
    genre_blocked,
    metadata_enabled,
)
from engine.transfer import (  # noqa: E402
    MAX_FILES,
    MAX_PER_FOLDER,
    capacity_report,
    drive_capacity,
    drive_song_map,
    iter_car_repack,
    iter_fill,
    iter_transfer,
    plan_cross_dedup,
)
from engine.dedupe import (  # noqa: E402
    SongIndex,
    apply_dedupe,
    canonical_files,
    plan_dedupe,
    song_key,
)
from engine.tagger import read_tags  # noqa: E402
from engine.drive_state import DriveMemory, drive_key  # noqa: E402
from engine.usb import (  # noqa: E402
    CLUSTER_OPTIONS,
    TSX_CLUSTER_BYTES,
    TSX_LABEL,
    ElevationRequired,
    UsbError,
    elevation_capabilities,
    format_for_tsx,
    format_streamed,
    list_usb_drives,
    resolve_usb_root,
)

from .jobs import JobConfig, JobManager  # noqa: E402
from .usb_watch import UsbWatcher  # noqa: E402
from engine.vpn import VpnController  # noqa: E402

WEB_DIR = PROJECT_ROOT / "web"
DEFAULT_OUTPUT = PROJECT_ROOT / "output"
DEFAULT_COOKIES_BROWSER = "firefox"


def _cookies_setting() -> str:
    """Cookies used for age-restricted videos (a signed-in session is required).

    A cookie-file export (``MUSICSAVER_COOKIES=/path/to/cookies.txt``) wins over
    reading a browser profile (``MUSICSAVER_COOKIES_BROWSER``, default Firefox),
    because the explicit file is the more specific choice.
    """
    return (
        os.environ.get("MUSICSAVER_COOKIES", "").strip()
        or os.environ.get("MUSICSAVER_COOKIES_BROWSER", "").strip()
        or DEFAULT_COOKIES_BROWSER
    )


manager = JobManager()
watcher = UsbWatcher()
vpn = VpnController()
# Which songs were delivered to which drive.  Persisted to .state/drives.json so
# it survives restarts; a second drive can then pick up where the first left off.
memory = DriveMemory()


def _mounted_drive(usb_root: Optional[str]) -> Optional[dict]:
    """The lsblk record for the drive mounted at *usb_root* (None if unknown)."""
    if not usb_root:
        return None

    target = os.path.realpath(usb_root)
    try:
        drives = list_usb_drives()
    except Exception:  # noqa: BLE001 - identification is best effort
        return None
    for drive in drives:
        for part in drive.get("partitions") or []:
            for mount in part.get("mountpoints") or []:
                if mount and os.path.realpath(mount) == target:
                    return drive
    return None


def _drive_key_for(usb_root: Optional[str]) -> str:
    return drive_key(_mounted_drive(usb_root), usb_root)


def _exclusion_for(usb_root: Optional[str]) -> set:
    """Songs delivered to other drives, when the memory switch is on."""
    if not memory.remember_previous or not usb_root:
        return set()
    return memory.keys_on_other_drives(_drive_key_for(usb_root))


def _owner_list(owners: dict) -> list:
    """Turn ``{drive label: file count}`` into a stable, largest-first list."""
    return [
        {"label": label, "songs": int(count)}
        for label, count in sorted(owners.items(), key=lambda item: (-item[1], item[0]))
    ]


def _remove_files(paths) -> int:
    """Delete exactly *paths* (cross-drive dedupe never touches anything else)."""
    removed = 0
    for item in paths:
        try:
            Path(item).unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _record_drive_job(job) -> None:
    """After a run, persist what the drive now holds."""
    root = getattr(job, "usb_root", None)
    if root:
        _record_drive(root)


def _record_drive(usb_root: Optional[str], replace: bool = False) -> None:
    """Save what is physically on *usb_root* into the persistent memory."""
    if not usb_root:
        return
    try:
        drive = _mounted_drive(usb_root)
        key = drive_key(drive, usb_root)
        memory.record_drive(drive, usb_root)
        songs = drive_song_map(usb_root)
        if replace:
            memory.replace_songs(key, songs)
        else:
            memory.merge_songs(key, songs)
    except Exception:  # noqa: BLE001 - memory must never break a transfer
        pass


def _mounted_paths(drive: Optional[dict]) -> list:
    paths: list = []
    for part in (drive or {}).get("partitions") or []:
        for mount in part.get("mountpoints") or []:
            if mount and os.path.isdir(mount):
                paths.append(mount)
    return paths


def _auto_record_drive(drive: Optional[dict]) -> None:
    """Learn what a just-inserted drive holds, without any user action.

    Without this, a stick the user never explicitly rescanned is invisible to
    the cross-drive guarantee: filling the second stick would happily copy the
    first stick's songs again.
    """
    for mount in _mounted_paths(drive):
        _record_drive(mount, replace=True)


watcher.on_insert = _auto_record_drive


@asynccontextmanager
async def lifespan(_app: FastAPI):
    watcher.start()
    try:
        yield
    finally:
        watcher.stop()


app = FastAPI(title="MusicSaver", version="0.1.0", lifespan=lifespan)

if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    index_file = WEB_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=500, detail="web/index.html missing")
    return FileResponse(str(index_file))


@app.get("/api/health")
async def health() -> dict:
    try:
        check_ffmpeg()
        ffmpeg_ok = True
    except Exception:
        ffmpeg_ok = False
    return {
        "status": "ok",
        "ffmpeg": ffmpeg_ok,
        "presets": len(list_presets()),
        "owned": owned.load().count,
    }


@app.get("/api/owned")
async def api_owned() -> dict:
    """What the persistent ownership manifest knows, even without output files."""
    registry = await asyncio.to_thread(owned.load)
    return {
        "count": registry.count,
        "sources": registry.sources,
        "updated_at": registry.updated_at,
        "path": str(registry.path),
    }


@app.get("/api/presets")
async def presets() -> dict:
    return {"presets": list_presets(), "default": DEFAULT_PRESET_ID}


# ===========================================================================
# Audio quality chooser: only audibly justified options are ever offered
# ===========================================================================


@app.get("/api/audio/options")
async def audio_options(target: str = "") -> dict:
    """Every format/bitrate/sample-rate the perceptual policy allows.

    ``targets`` carries one matrix per playback path (USB flash drive and
    iPhone/iPod), each with its own ``best`` audible selection.  ``hidden``
    explains the options a conventional bitrate dropdown would show (MP3 320,
    FLAC/WAV, 96 kHz, surround, ...) with the reason each one is absent, so the
    UI can explain instead of offering a setting that only costs disk space.
    Pass ``?target=iphone`` for that target's top-level matrix.
    """
    try:
        return audio_quality.options_payload(target=target or None)
    except audio_quality.QualityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _custom_quality_preset(
    codec: str,
    bitrate_kbps: int,
    sample_rate: int,
    target: str = audio_quality.DEFAULT_TARGET_ID,
) -> Optional[Preset]:
    """Resolve optional custom-quality fields to a validated ``Preset``.

    Returns ``None`` when no codec was selected (the named-preset path).  A
    partial selection (bitrate or sample rate without a codec) is a client
    error: silently falling back would ignore the user's choice.  Omitted knobs
    are filled from the codec's recommended bitrate and the matrix default rate
    so choosing only a codec still produces a valid preset.  ``target`` is the
    playback path; the matrix rejects codecs it cannot play.
    """
    codec_id = (codec or "").strip()
    if not codec_id:
        if bitrate_kbps or sample_rate:
            raise HTTPException(
                status_code=400,
                detail="codec is required when bitrate_kbps or sample_rate is set",
            )
        return None

    option = next(
        (item for item in audio_quality.CODECS if item.id == codec_id.lower()), None
    )
    if bitrate_kbps:
        kbps = bitrate_kbps
    elif option is not None:
        kbps = option.recommended_bitrate_kbps
    else:
        # Unknown codec: let build_preset raise its explanatory QualityError.
        kbps = audio_quality.DEFAULT_BITRATE_KBPS
    hz = sample_rate or audio_quality.DEFAULT_SAMPLE_RATE
    try:
        return audio_quality.build_preset(codec_id, kbps, hz, target=target)
    except audio_quality.QualityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ===========================================================================
# Search / preview / add-to-library (the Search tab)
# ===========================================================================


def _row_int(value: Any) -> Optional[int]:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def track_from_row(row: Any, row_index: int = 0) -> Track:
    """Map one search-result row to a :class:`Track`.

    This is the single row -> Track helper; every catalogue source must go
    through it so the add-to-library path never forks.
    """
    data = row if isinstance(row, dict) else {}
    title = str(data.get("title") or "").strip()
    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or "").strip()
    year = data.get("year")
    year_text = str(year).strip() if year not in (None, "") else None
    explicit = data.get("explicit")
    if not isinstance(explicit, bool):
        explicit = None
    source_ref = data.get("id")
    return Track(
        title=title,
        artist=artist,
        album=album,
        track_number=_row_int(data.get("track_number")),
        disc_number=_row_int(data.get("disc_number")),
        year=year_text or None,
        source_ref=str(source_ref) if source_ref not in (None, "") else None,
        row_index=row_index,
        explicit=explicit,
    )


def _owned_index(output_root: Path) -> SongIndex:
    """Normalised (artist, title) index over what the library already owns.

    The existing ``engine.dedupe`` helpers are used unchanged.  Scanning the
    output root covers both ``output/All Songs`` and ``output/library-v2`` (and
    any other audio under it) and yields exactly the ``song_key()`` identity the
    pipeline and the USB code already agree on.
    """
    index = SongIndex()
    if output_root.is_dir():
        index.scan(output_root)
    return index


class LibraryQuality(BaseModel):
    """A quality-chooser selection: target plus codec/bitrate/sample rate."""

    codec: str = ""
    bitrate_kbps: int = 0
    sample_rate: int = 0
    target: str = ""


class LibraryAddRequest(BaseModel):
    items: Any = None
    preset: Optional[str] = None
    force: bool = False
    # When present, the perceptual quality chooser wins over ``preset``.
    quality: Optional[LibraryQuality] = None


@app.get("/api/search")
async def api_search(q: str = "", limit: int = 20) -> dict:
    """Search the catalogue; results are provider-neutral rows."""
    query = (q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="q is required")
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = 20
    wanted = max(1, min(wanted, 50))
    return await asyncio.to_thread(catalog.search, query, wanted)


class _PreviewRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a preview redirect only to another allowed host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not catalog.preview_allowed(newurl):
            raise urllib.error.HTTPError(
                newurl, code, "redirect to a disallowed host", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _redact_preview_path(value: str) -> str:
    """Drop the query string of /api/preview from a log message.

    The proxied URL can carry a signed token/query string; neither our own
    handler nor uvicorn's access log may persist it.
    """
    if "/api/preview?" in value:
        return value.split("?", 1)[0] + "?src=<redacted>"
    return value


class _PreviewAccessLogFilter(logging.Filter):
    """Redact the preview URL from uvicorn's access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(
                _redact_preview_path(arg) if isinstance(arg, str) else arg
                for arg in args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(_PreviewAccessLogFilter())


_PREVIEW_EXTENSION_TYPES = {
    ".m4a": "audio/mp4",
    ".aac": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
}

# iTunes serves its .m4a previews as "audio/x-m4p", the legacy label for
# protected AAC, although the bytes are a plain MP4 container.  Report the
# correct media type instead of the misleading vendor one.
_PREVIEW_UPSTREAM_ALIASES = {"audio/x-m4p": "audio/mp4"}


def preview_content_type(upstream_type: str, url: str) -> str:
    """Choose the Content-Type for a proxied preview.

    An upstream ``audio/*`` type is authoritative and passed through
    verbatim (apart from correcting the legacy ``audio/x-m4p`` label);
    otherwise the URL extension decides, and anything unknown becomes a
    generic binary stream.  Never trust a non-audio upstream type.
    """
    upstream = (upstream_type or "").strip()
    if upstream.lower().startswith("audio/"):
        return _PREVIEW_UPSTREAM_ALIASES.get(upstream.lower(), upstream)
    path = urllib.parse.urlsplit(url or "").path
    return _PREVIEW_EXTENSION_TYPES.get(
        Path(path).suffix.lower(), "application/octet-stream"
    )


def _open_preview(url: str, range_header: Optional[str]):
    request = urllib.request.Request(
        url, headers={"User-Agent": "MusicSaver/0.1 (preview proxy)"}
    )
    if range_header:
        request.add_header("Range", range_header)
    opener = urllib.request.build_opener(_PreviewRedirectHandler())
    return opener.open(request, timeout=catalog.REQUEST_TIMEOUT)


@app.get("/api/preview")
async def api_preview(request: Request, src: str = ""):
    """Stream a catalogue preview through the server.

    The remote URL is never exposed to the browser and never logged here.  The
    SSRF guard runs first, then the browser's Range header is passed through so
    seeking works without downloading the whole clip.
    """
    preview_url = (src or "").strip()
    if not catalog.preview_allowed(preview_url):
        raise HTTPException(status_code=400, detail="preview URL is not allowed")

    try:
        upstream = await asyncio.to_thread(
            _open_preview, preview_url, request.headers.get("range")
        )
    except urllib.error.HTTPError:
        # Never echo the URL: it may carry a signed token or query string.
        raise HTTPException(
            status_code=502, detail="preview source rejected the request"
        ) from None
    except Exception:  # noqa: BLE001 - network/timeout problems are a bad gateway
        raise HTTPException(
            status_code=502, detail="preview source unavailable"
        ) from None

    status_code = 206 if getattr(upstream, "status", None) == 206 else 200
    headers = {
        "Content-Type": preview_content_type(
            upstream.headers.get("Content-Type") or "", preview_url
        ),
        "Cache-Control": "public, max-age=3600",
        "Accept-Ranges": "bytes",
    }
    content_range = upstream.headers.get("Content-Range")
    if content_range:
        headers["Content-Range"] = content_range
    content_length = upstream.headers.get("Content-Length")
    if content_length:
        headers["Content-Length"] = content_length

    def chunks():
        try:
            while True:
                chunk = upstream.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001 - close is best effort
                pass

    return StreamingResponse(chunks(), status_code=status_code, headers=headers)


@app.post("/api/library/add")
async def api_library_add(req: LibraryAddRequest) -> dict:
    """Queue the selected search rows into the normal conversion job path."""
    if req.items is None:
        raise HTTPException(status_code=400, detail="items is required")
    if not isinstance(req.items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    if not req.items:
        raise HTTPException(status_code=400, detail="items must not be empty")

    target_id = (
        (req.quality.target if req.quality is not None else "") or ""
    ).strip().lower() or audio_quality.DEFAULT_TARGET_ID
    if req.quality is not None:
        override = _custom_quality_preset(
            req.quality.codec,
            req.quality.bitrate_kbps,
            req.quality.sample_rate,
            target=target_id,
        )
        if override is None:
            raise HTTPException(
                status_code=400, detail="quality.codec is required"
            )
        preset_id = override.id
        audio_spec = audio_quality.spec_from_preset(override, target=target_id)
    else:
        override = None
        preset_id = (req.preset or "").strip() or DEFAULT_PRESET_ID
        try:
            named_preset = get_preset(preset_id)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audio_spec = audio_quality.spec_from_preset(named_preset, target=target_id)

    output_root = Path(DEFAULT_OUTPUT)
    # Indexing the library reads tags, so it runs off the event loop.  The
    # manifest covers songs whose files are not on this machine (an offline
    # laptop library), so it is unioned with the scan.
    index = await asyncio.to_thread(_owned_index, output_root)
    registry = await asyncio.to_thread(owned.load)
    manifest_keys = registry.keys

    tracks: list = []
    skipped: list = []
    for position, row in enumerate(req.items, start=1):
        track = track_from_row(row, row_index=position)
        if not track.title or not track.artist:
            row_id = row.get("id") if isinstance(row, dict) else ""
            label = (
                " - ".join(part for part in (track.artist, track.title) if part)
                or str(row_id or "")
                or f"row {position}"
            )
            missing = "title" if not track.title else "artist"
            skipped.append({"label": label, "reason": f"missing {missing}"})
            continue
        if not req.force:
            key = song_key(track.artist, track.title)
            if key in manifest_keys:
                skipped.append(
                    {
                        "label": track.label(),
                        "reason": "already owned",
                        "source": "manifest",
                    }
                )
                continue
            if key in index:
                skipped.append(
                    {"label": track.label(), "reason": "already in library"}
                )
                continue
        tracks.append(track)

    if not tracks:
        return {
            "job_id": None,
            "accepted": 0,
            "skipped": skipped,
            "audio": audio_spec,
        }

    config = JobConfig(
        tracks=tracks,
        # Resolve against the library first, then download only what is missing.
        source_dir=str(output_root),
        output_dir=str(output_root),
        preset_id=preset_id,
        preset_override=override,
        audio_spec=audio_spec,
        enable_download=True,
        skip_existing=True,
        dedupe=True,
        # The search pick is the curation decision: no USB copy, no curation.
        transfer_to_usb=False,
        apply_curation=False,
        metadata=metadata_enabled(),
        cookies=_cookies_setting(),
        usb_max_songs=memory.max_songs,
    )
    job = manager.create(config, on_finish=_record_drive_job)
    manager.start(job)
    return {
        "job_id": job.id,
        "accepted": len(tracks),
        "skipped": skipped,
        "audio": audio_spec,
    }


# ===========================================================================
# Local library: search what is already on disk, preview it path-safely
# ===========================================================================

# Media types for files this app itself writes or organises.  The preview
# endpoint streams bytes straight from disk, so the type must come from the
# extension the resolver already whitelisted.
_LIBRARY_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/mp4",
    ".wma": "audio/x-ms-wma",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
}


@app.get("/api/library/search")
async def library_search(q: str = "", root: str = "", limit: int = 50) -> dict:
    """Search the local library folder (default: the app's output dir).

    A missing folder is a 404, not an empty result: the UI must be able to say
    "that folder is not there" instead of claiming the library holds no match.
    ``library.search`` itself is tolerant of a missing root (it is also used by
    callers that legitimately point at a folder that does not exist yet), so the
    existence check lives here, at the HTTP boundary.
    """
    folder = Path((root or "").strip() or str(DEFAULT_OUTPUT)).expanduser()
    if not folder.is_dir():
        raise HTTPException(
            status_code=404, detail=f"library folder not found: {folder}"
        )
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = library.DEFAULT_LIMIT
    wanted = max(1, min(wanted, library.MAX_LIMIT))
    result = await asyncio.to_thread(library.search, str(folder), q or "", wanted)
    result["limit"] = wanted
    return result


@app.get("/api/library/preview")
async def library_preview(root: str = "", path: str = ""):
    """Stream one local audio file for in-browser preview (Range-capable).

    ``library.resolve_audio`` is the security boundary: it rejects absolute
    paths, traversal, null bytes, non-audio suffixes, directory targets and
    symlinks escaping the root.  Starlette's FileResponse answers the browser's
    Range requests, so seeking in the preview works.
    """
    try:
        target = await asyncio.to_thread(library.resolve_audio, root, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="preview file not found")
    media_type = _LIBRARY_MEDIA_TYPES.get(
        target.suffix.lower(), "application/octet-stream"
    )
    return FileResponse(
        str(target),
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/vpn/status")
async def vpn_status() -> dict:
    """Report whether WireGuard rotation is usable and what the current IP is."""
    return await asyncio.to_thread(vpn.status)


class VpnImportRequest(BaseModel):
    dir: str = ""


@app.post("/api/vpn/import")
async def vpn_import(req: VpnImportRequest) -> dict:
    """Import WireGuard .conf files from a folder as NetworkManager connections."""
    result = await asyncio.to_thread(vpn.import_configs, req.dir.strip() or None)
    return {"result": result, "status": await asyncio.to_thread(vpn.status)}


@app.post("/api/vpn/rotate")
async def vpn_rotate() -> dict:
    """Bring down the active config and bring up the next one."""
    ok = await asyncio.to_thread(vpn.rotate)
    return {"ok": ok, "status": await asyncio.to_thread(vpn.status)}


class UsbFormatRequest(BaseModel):
    device: str
    confirm: str
    cluster_bytes: int = TSX_CLUSTER_BYTES
    label: str = TSX_LABEL
    erase: str = "reset"
    method: str = "auto"
    dry_run: bool = False


class UsbTransferRequest(BaseModel):
    output_dir: str = ""
    device: str = ""
    layout: str = "car"  # "car" flattens into Disc NN folders; "mirror" keeps artist/album
    dedupe: bool = True
    prune: bool = False  # delete drive files that are not part of the deduped plan


class DedupeRequest(BaseModel):
    root: str = ""
    device: str = ""
    apply: bool = False
    # "this-drive" removes extra copies within the scanned folder (historical
    # behaviour); "all-drives" removes songs the scanned drive received even
    # though another drive already has them.
    scope: str = "this-drive"


class UsbFillRequest(BaseModel):
    output_dir: str = ""
    device: str = ""
    max_files: int = MAX_FILES
    max_per_folder: int = MAX_PER_FOLDER
    order: str = "newest"  # "newest" (recent conversions first) or "path"
    dedupe_existing: bool = True


@app.get("/api/usb")
async def usb_list() -> dict:
    drives = await asyncio.to_thread(list_usb_drives)
    caps = await asyncio.to_thread(elevation_capabilities)
    return {
        "drives": drives,
        "elevation": caps,
        "spec": {
            "filesystem": "FAT32",
            "partition_table": "MBR (msdos)",
            "partition_type": "0x0C (FAT32 LBA)",
            "cluster_bytes": TSX_CLUSTER_BYTES,
            "cluster_options": list(CLUSTER_OPTIONS),
            "label": TSX_LABEL,
            "max_recommended_bytes": 32 * 1024 ** 3,
        },
    }


@app.get("/api/usb/events")
async def usb_events():
    queue = watcher.subscribe()

    async def event_generator():
        try:
            drives = await asyncio.to_thread(watcher.snapshot)
            yield {"data": json.dumps({"type": "snapshot", "drives": drives})}
            while True:
                event = await queue.get()
                yield {"data": json.dumps(event)}
        finally:
            watcher.unsubscribe(queue)

    return EventSourceResponse(event_generator())


@app.post("/api/usb/format")
async def usb_format(req: UsbFormatRequest) -> dict:
    # Destructive: require the caller to repeat the exact device path.
    if req.confirm != req.device:
        raise HTTPException(
            status_code=400,
            detail="Confirmation must repeat the device path exactly.",
        )
    try:
        result = await asyncio.to_thread(
            format_for_tsx,
            req.device,
            req.cluster_bytes,
            req.label,
            req.erase,
            req.method,
            req.dry_run,
        )
    except ElevationRequired as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "elevation_required", "message": str(exc)},
        ) from exc
    except UsbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    drives = await asyncio.to_thread(list_usb_drives)
    return {"result": result, "drives": drives}


@app.post("/api/usb/format/stream")
async def usb_format_stream(req: UsbFormatRequest):
    """Stream NDJSON progress events while the drive is formatted."""
    if req.confirm != req.device:
        raise HTTPException(
            status_code=400,
            detail="Confirmation must repeat the device path exactly.",
        )

    def event_source():
        try:
            for event in format_streamed(
                req.device,
                req.cluster_bytes,
                req.label,
                req.erase,
                req.method,
                req.dry_run,
            ):
                yield json.dumps(event) + "\n"
            usb_root = resolve_usb_root(req.device, auto_mount=True)
            drives = list_usb_drives()
            yield json.dumps(
                {"type": "drives", "drives": drives, "usb_root": usb_root}
            ) + "\n"
        except ElevationRequired as exc:
            yield json.dumps(
                {"type": "error", "code": "elevation_required", "message": str(exc)}
            ) + "\n"
        except UsbError as exc:
            yield json.dumps({"type": "error", "message": str(exc)}) + "\n"
        except Exception as exc:  # noqa: BLE001
            yield json.dumps(
                {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            ) + "\n"

    return StreamingResponse(event_source(), media_type="application/x-ndjson")


@app.post("/api/usb/transfer")
async def usb_transfer(req: UsbTransferRequest):
    """Stream NDJSON progress while copying the output tree to the USB."""
    out_dir = req.output_dir.strip() or str(DEFAULT_OUTPUT)
    layout = req.layout.strip().lower() or "car"

    def event_source():
        usb_root = None
        try:
            usb_root = resolve_usb_root(req.device or None, auto_mount=True)
            if not usb_root:
                yield json.dumps(
                    {
                        "type": "error",
                        "message": "No mounted USB drive found. Insert the drive (or mount it) and retry.",
                    }
                ) + "\n"
                return
            capacity = capacity_report(out_dir)
            # Songs recorded on another, non-cleared drive must not be copied
            # again here — not in the Disc layout, and not in the mirror layout.
            exclude_keys = _exclusion_for(usb_root)
            yield json.dumps(
                {
                    "type": "start",
                    "usb_root": usb_root,
                    "output_dir": out_dir,
                    "layout": layout,
                    "capacity": capacity,
                    "skipped_elsewhere": len(exclude_keys),
                }
            ) + "\n"
            events = (
                iter_car_repack(
                    out_dir,
                    usb_root,
                    dedupe=req.dedupe,
                    prune=req.prune,
                    exclude_keys=exclude_keys,
                )
                if layout == "car"
                else iter_transfer(out_dir, usb_root, exclude_keys=exclude_keys)
            )
            for event in events:
                yield json.dumps(event) + "\n"
            drives = list_usb_drives()
            yield json.dumps({"type": "drives", "drives": drives}) + "\n"
        except Exception as exc:  # noqa: BLE001
            yield json.dumps(
                {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            ) + "\n"
        finally:
            if usb_root:
                _record_drive(usb_root)

    return StreamingResponse(event_source(), media_type="application/x-ndjson")


@app.get("/api/usb/capacity")
async def usb_capacity(device: str = "") -> dict:
    """How full the mounted drive is, how many songs fit, and what is remembered."""
    usb_root = await asyncio.to_thread(resolve_usb_root, device or None, True)
    if not usb_root:
        return {
            "mounted": False,
            "message": "No mounted USB drive found.",
            "remember_previous_drives": memory.remember_previous,
            "drives": memory.summary()["drives"],
            "cross_drive_duplicates": 0,
            "cross_drive_owners": [],
        }
    limit = memory.max_songs
    try:
        cap = await asyncio.to_thread(drive_capacity, usb_root, limit, MAX_PER_FOLDER)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

    drive = await asyncio.to_thread(_mounted_drive, usb_root)
    key = drive_key(drive, usb_root)
    # Opening the USB tab refreshes the record of a drive this app already knows,
    # so the panel and the cross-drive guarantee reflect what is physically on
    # the stick.  It must NOT create a record for an unknown stick: a drive
    # becomes known by being filled/written by a job or explicitly via "Update
    # list from this drive" (/api/drives/rescan) — otherwise "Forget" could not
    # leave a cleared drive behind, and its songs would never be released.
    if memory.remember_previous and memory.get(key) is not None:
        await asyncio.to_thread(_record_drive, usb_root, True)
    record = memory.get(key)
    remember = memory.remember_previous
    # song key -> label of the other drive that holds it.
    other_songs = await asyncio.to_thread(memory.songs_on_other_drives, key) if remember else {}
    cross = {"duplicates": 0, "groups": 0, "owners": {}}
    cross_error: Optional[str] = None
    if other_songs:
        try:
            cross = await asyncio.to_thread(plan_cross_dedup, usb_root, other_songs)
        except Exception as exc:  # noqa: BLE001 - one bad file must not break the panel
            cross_error = f"{type(exc).__name__}: {exc}"
    result = {
        "mounted": True,
        "usb_root": usb_root,
        **cap,
        "drive_key": key,
        "known_drive": record is not None,
        "recorded_songs": len(record.songs) if record else 0,
        "last_sync": record.last_sync if record else None,
        "remember_previous_drives": remember,
        "max_songs": limit,
        "skipped_elsewhere": len(other_songs),
        "cross_drive_duplicates": int(cross["duplicates"]),
        "cross_drive_groups": int(cross["groups"]),
        "cross_drive_owners": _owner_list(cross["owners"]),
        "record_mismatch": bool(record) and len(record.songs) != cap["files"],
        "drives": memory.summary(key)["drives"],
    }
    if cross_error:
        result["cross_drive_error"] = cross_error
    return result


@app.post("/api/usb/fill")
async def usb_fill(req: UsbFillRequest):
    """Top the drive up with songs it does not already have, never past the cap.

    Every song already on the drive is indexed first (by tags, with a filename
    fallback), so a song can never be added twice.  The plan stops at
    ``max_files`` and at ``max_per_folder`` per Disc folder.
    """
    out_dir = req.output_dir.strip() or str(DEFAULT_OUTPUT)
    order = req.order.strip().lower() or "newest"

    def event_source():
        usb_root = None
        try:
            usb_root = resolve_usb_root(req.device or None, auto_mount=True)
            if not usb_root:
                yield json.dumps(
                    {
                        "type": "error",
                        "message": "No mounted USB drive found. Insert the drive (or mount it) and retry.",
                    }
                ) + "\n"
                return
            key = _drive_key_for(usb_root)
            excluded = memory.keys_on_other_drives(key) if memory.remember_previous else set()
            # The configured song cap wins when it is the stricter of the two.
            limit = min(max(1, req.max_files), memory.max_songs)
            for event in iter_fill(
                out_dir,
                usb_root,
                max_files=limit,
                max_per_folder=max(1, req.max_per_folder),
                order=order,
                exclude_keys=excluded,
                dedupe_existing=req.dedupe_existing,
            ):
                yield json.dumps(event) + "\n"
            yield json.dumps(
                {"type": "capacity", "capacity": drive_capacity(usb_root, limit, req.max_per_folder)}
            ) + "\n"
            yield json.dumps(
                {
                    "type": "memory",
                    "drive_key": key,
                    "remember_previous_drives": memory.remember_previous,
                    "drives": memory.summary(key)["drives"],
                }
            ) + "\n"
            yield json.dumps({"type": "drives", "drives": list_usb_drives()}) + "\n"
        except Exception as exc:  # noqa: BLE001
            yield json.dumps(
                {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            ) + "\n"
        finally:
            # Persist what the drive holds even if the client disconnected early.
            if usb_root:
                _record_drive(usb_root)

    return StreamingResponse(event_source(), media_type="application/x-ndjson")


async def _dedupe_across_drives(path: Path, apply: bool) -> dict:
    """Remove songs on *path* that another, non-cleared drive already holds.

    Only audio files are ever considered (``plan_cross_dedup`` scans audio), so
    wallpapers, notes and other non-audio files are untouchable here.
    """
    key = await asyncio.to_thread(_drive_key_for, str(path))
    other_songs = (
        await asyncio.to_thread(memory.songs_on_other_drives, key)
        if memory.remember_previous
        else {}
    )
    try:
        report = await asyncio.to_thread(plan_cross_dedup, path, other_songs)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    result = {
        "root": str(path),
        "scope": "all-drives",
        "drive_key": key,
        "files": report["files"],
        "unique": max(0, report["files"] - report["duplicates"]),
        "duplicates": report["duplicates"],
        "groups": report["groups"],
        "remove": list(report["remove"]),
        "owners": _owner_list(report["owners"]),
        "removed": 0,
        "applied": False,
        "remember_previous_drives": memory.remember_previous,
    }
    if apply and report["remove"]:
        result["removed"] = await asyncio.to_thread(_remove_files, report["remove"])
        result["applied"] = True
        result["remove"] = result["remove"][:200]
    if apply:
        # Rescan the drive so the released songs stop being recorded as present.
        await asyncio.to_thread(_record_drive, str(path), True)
    return result


@app.post("/api/usb/dedupe")
async def usb_dedupe(req: DedupeRequest) -> dict:
    """Scan a folder (usually the drive) for repeated songs, optionally deleting them.

    ``scope="this-drive"`` (the default, historical behaviour) keeps the first
    copy of every song on the scanned drive and removes the extra copies, so a
    re-run never leaves ``(2)`` files behind.

    ``scope="all-drives"`` removes a file only when its song key is recorded on
    *another* drive: it restores the "one song, one stick" guarantee for a drive
    that was filled before the cross-drive memory existed.  Non-audio files are
    never touched and the run reports the other drives that own the songs.
    """
    scope = (req.scope or "this-drive").strip().lower().replace("_", "-")
    if scope not in ("this-drive", "all-drives"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"unknown scope: {req.scope!r} "
                "(use 'this-drive' or 'all-drives')"
            ),
        )
    root = req.root.strip() or req.device.strip()
    if not root:
        root = await asyncio.to_thread(resolve_usb_root, None, True) or ""
    if not root:
        raise HTTPException(status_code=400, detail="No folder or mounted USB drive found.")
    path = Path(root)
    if not path.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {path}")
    if scope == "all-drives":
        return await _dedupe_across_drives(path, req.apply)
    try:
        report = await asyncio.to_thread(plan_dedupe, path)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    result = report.as_dict()
    result["root"] = str(path)
    result["scope"] = "this-drive"
    result["removed"] = 0
    result["applied"] = False
    if req.apply and report.remove:
        result["removed"] = await asyncio.to_thread(apply_dedupe, report)
        result["applied"] = True
        result["remove"] = result["remove"][:200]
    if req.apply:
        await asyncio.to_thread(_record_drive, str(path), True)
    return result


class LibraryCleanRequest(BaseModel):
    root: str = ""
    duplicates: bool = True
    house: bool = True
    apply: bool = False
    strict_versions: bool = False


def _clean_library(root: Path, req: LibraryCleanRequest) -> dict:
    """Preview or remove duplicate files and house tracks from a library tree."""
    result: dict = {
        "root": str(root),
        "applied": False,
        "metadata": metadata_enabled(),
        "duplicates": 0,
        "duplicates_removed": 0,
        "house_matches": 0,
        "house_removed": 0,
        "house_checked": 0,
        "house_unmatched": 0,
        "house_files": [],
        "delete": [],
    }
    if req.duplicates:
        report = plan_dedupe(root, strict_versions=req.strict_versions)
        result["duplicates"] = len(report.remove)
        result["duplicate_files"] = [str(p) for p in report.remove][:200]
        if req.apply and report.remove:
            result["duplicates_removed"] = apply_dedupe(report)
            result["applied"] = True

    if req.house:
        blocked = load_config().blocked_genres
        if not blocked:
            result["house_error"] = "blocked_genres is empty in curation.yaml"
        elif not metadata_enabled():
            result["house_error"] = "online metadata is disabled (MUSICSAVER_METADATA=off)"
        else:
            lookup = MetadataLookup()
            # Check each song once, not every physical copy of it.
            for path in canonical_files(root, strict_versions=req.strict_versions):
                tags = read_tags(path)
                artist = tags.get("artist") or ""
                title = tags.get("title") or ""
                if not artist or not title:
                    result["house_unmatched"] += 1
                    continue
                result["house_checked"] += 1
                metadata = lookup.lookup(artist, title, tags.get("album", ""))
                if metadata is None:
                    result["house_unmatched"] += 1
                    continue
                if genre_blocked(metadata.genres, blocked):
                    result["house_matches"] += 1
                    result["house_files"].append(
                        {"path": str(path), "genres": list(metadata.genres)}
                    )
            lookup.flush()
            result["house_files"] = result["house_files"][:500]
            if req.apply:
                removed = 0
                for item in result["house_files"]:
                    try:
                        Path(item["path"]).unlink()
                        removed += 1
                    except OSError:
                        continue
                result["house_removed"] = removed
                result["applied"] = result["applied"] or bool(removed)

    result["delete"] = [
        *(result.get("duplicate_files") or []),
        *[item["path"] for item in (result.get("house_files") or [])],
    ][:800]
    return result


@app.post("/api/library/clean")
async def library_clean(req: LibraryCleanRequest) -> dict:
    """Remove duplicate files and/or house tracks from the converted library.

    ``apply=false`` is a read-only preview: it reports what would be removed.
    Only audio files are ever considered; wallpapers/notes/other files are
    untouched. House matching needs online metadata (cached on disk).
    """
    root = Path(req.root.strip() or str(DEFAULT_OUTPUT))
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {root}")
    result = await asyncio.to_thread(_clean_library, root, req)
    # A clean run may have deleted files, so the cached search index for this
    # tree can no longer be trusted.
    await asyncio.to_thread(library.invalidate, root)
    return result


@app.get("/api/drives")
async def drives_list() -> dict:
    """Every drive this app remembers, plus the cross-drive memory switch."""
    usb_root = await asyncio.to_thread(resolve_usb_root, None, True)
    current = drive_key(_mounted_drive(usb_root), usb_root) if usb_root else None
    summary = memory.summary(current)
    summary["usb_root"] = usb_root
    summary["current_key"] = current
    return summary


class DrivePreferenceRequest(BaseModel):
    remember_previous_drives: Optional[bool] = None
    max_songs: Optional[int] = None


@app.post("/api/drives/preference")
async def drives_preference(req: DrivePreferenceRequest) -> dict:
    """Turn the cross-drive memory on or off, and/or change the per-drive song cap."""
    if req.remember_previous_drives is not None:
        memory.set_remember_previous(req.remember_previous_drives)
    if req.max_songs is not None:
        memory.set_max_songs(req.max_songs)
    usb_root = await asyncio.to_thread(resolve_usb_root, None, True)
    current = drive_key(_mounted_drive(usb_root), usb_root) if usb_root else None
    return memory.summary(current)


@app.post("/api/drives/rescan")
async def drives_rescan(req: DedupeRequest) -> dict:
    """Replace a drive's remembered song list with what is physically on it now."""
    root = req.root.strip() or req.device.strip()
    if not root:
        root = await asyncio.to_thread(resolve_usb_root, None, True) or ""
    if not root:
        raise HTTPException(status_code=400, detail="No folder or mounted USB drive found.")
    path = Path(root)
    if not path.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {path}")
    key = drive_key(await asyncio.to_thread(_mounted_drive, str(path)), str(path))
    songs = await asyncio.to_thread(drive_song_map, str(path))
    record = memory.replace_songs(key, songs)
    return {"drive_key": key, "songs": len(record.songs), "usb_root": str(path)}


@app.delete("/api/drives")
async def drives_forget(key: str = "") -> dict:
    """Release one drive: its songs stop blocking other drives.

    This is the "cleared" release the UI exposes.  The record is dismissed (it is
    what holds the songs), so the same songs may be delivered to another stick.
    """
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    if not memory.clear_drive(key):
        raise HTTPException(status_code=404, detail=f"unknown drive: {key}")
    summary = memory.summary()
    summary["released"] = key
    return summary


class CurationRequest(BaseModel):
    stage: str = "manifest"
    csv_path: str = ""
    music_dir: str = ""
    manifest_dir: str = ""
    drop_singles: bool = False
    threshold: float = 0.80


@app.post("/api/curate")
async def curate(req: CurationRequest) -> dict:
    """Run a curation stage against a playlist CSV + music folder."""
    stage = req.stage.strip().lower()
    csv_path = req.csv_path.strip()
    music_dir = req.music_dir.strip() or str(DEFAULT_OUTPUT)
    manifest_dir = req.manifest_dir.strip() or str(DEFAULT_OUTPUT)
    config = load_config()
    try:
        if stage == "manifest":
            if not csv_path:
                raise HTTPException(status_code=400, detail="csv_path is required")
            result = await asyncio.to_thread(
                build_manifest, csv_path, manifest_dir, config, drop_singles=req.drop_singles
            )
        elif stage == "remaining":
            if not csv_path:
                raise HTTPException(status_code=400, detail="csv_path is required")
            result = await asyncio.to_thread(
                compute_remaining,
                csv_path,
                music_dir,
                manifest_dir,
                config,
                drop_singles=req.drop_singles,
                threshold=req.threshold,
            )
        elif stage == "strip":
            result = await asyncio.to_thread(strip_bloat, music_dir, False)
        else:
            raise HTTPException(status_code=400, detail=f"unknown stage: {req.stage}")
    except HTTPException:
        raise
    except CurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"{type(exc).__name__}: {exc}") from exc
    return {"stage": stage, "result": result}


def _parse_csv(csv_bytes: Optional[bytes], csv_path: Optional[str]):
    """Parse a CSV upload/path or a plain `Artist - Title` manifest."""
    if csv_bytes:
        return load_playlist(csv_bytes)
    if csv_path:
        return load_playlist(csv_path)
    raise HTTPException(status_code=400, detail="Provide a CSV file upload or a csv_path.")


@app.post("/api/inspect")
async def inspect(
    csv: Optional[UploadFile] = File(default=None),
    csv_path: Optional[str] = Form(default=None),
) -> dict:
    try:
        data = await csv.read() if csv is not None else None
        result = _parse_csv(data, csv_path)
    except CSVFormatError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read CSV: {exc}") from exc
    curation = load_config()
    kept, dropped = filter_tracks(result.tracks, curation)
    return {
        "summary": result.summary(),
        "preview": [
            {
                "row": t.row_index,
                "artist": t.artist,
                "title": t.title,
                "album": t.album,
                "explicit": t.explicit,
            }
            for t in result.tracks[:10]
        ],
        "curation": {
            "kept": len(kept),
            "dropped": len(dropped),
            "examples": [item["label"] for item in dropped[:8]],
            "blocked_genres": list(curation.blocked_genres),
        },
        "metadata": metadata_enabled(),
    }


def _curation_response(
    apply_curation: bool,
    dropped: list,
    blocked_genres: list,
    curation: object,
) -> dict:
    """Describe curation truthfully: never claim a filter ran when it did not."""
    configured = list(getattr(curation, "blocked_genres", []))
    return {
        "applied": bool(apply_curation),
        "dropped": len(dropped),
        "examples": [item["label"] for item in dropped[:8]],
        # The active list is empty whenever curation is off, so a client cannot
        # mistake the configured rules for an applied filter.
        "blocked_genres": list(blocked_genres) if apply_curation else [],
        "blocked_genres_active": bool(apply_curation and blocked_genres),
        # Informational only: what curation.yaml holds but this job ignored.
        "ignored_blocked_genres": [] if apply_curation else configured,
        "note": (
            ""
            if apply_curation
            else "curation is off for this job: no rows or genres were filtered"
        ),
    }


@app.post("/api/jobs")
async def create_job(
    csv: Optional[UploadFile] = File(default=None),
    csv_path: Optional[str] = Form(default=None),
    source_dir: str = Form(default=""),
    output_dir: str = Form(default=""),
    preset: str = Form(default=DEFAULT_PRESET_ID),
    codec: str = Form(default=""),
    bitrate_kbps: int = Form(default=0),
    sample_rate: int = Form(default=0),
    target: str = Form(default=""),
    enable_download: bool = Form(default=True),
    transfer_to_usb: bool = Form(default=True),
    dedupe: bool = Form(default=True),
    usb_device: str = Form(default=""),
    rotate_ip: bool = Form(default=False),
    apply_curation: bool = Form(default=True),
) -> dict:
    try:
        data = await csv.read() if csv is not None else None
        result = _parse_csv(data, csv_path)
    except CSVFormatError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read CSV: {exc}") from exc

    # The quality chooser wins when the caller picked a codec; otherwise the
    # named preset is validated and used exactly as before.  A target supplied
    # explicitly also locks the named-preset path (the web UI always supplies
    # one); omitting it keeps legacy CLI/API behaviour intact.
    target_raw = (target or "").strip().lower()
    target_id = target_raw or audio_quality.DEFAULT_TARGET_ID
    override = _custom_quality_preset(
        codec, bitrate_kbps, sample_rate, target=target_id
    )
    if override is not None:
        preset_id = override.id
        audio_spec = audio_quality.spec_from_preset(override, target=target_id)
    else:
        try:
            named_preset = get_preset(preset)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if target_raw:
            try:
                audio_quality.validate_preset_for_target(named_preset, target_id)
            except audio_quality.QualityError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        preset_id = preset
        audio_spec = audio_quality.spec_from_preset(named_preset, target=target_id)

    # Curation (curation.yaml) is one switch, all or nothing: it covers the
    # banned-artist/keyword rows dropped here AND the blocked-genre filter the
    # job applies to online metadata. With the switch off nothing may be
    # dropped, so the job gets no blocked list at all — a leftover list here
    # silently removed 38 of 1,386 rows from a rebuild run that had curation off.
    curation = load_config()
    dropped: list = []
    tracks = result.tracks
    blocked_genres: list = []
    if apply_curation:
        tracks, dropped = filter_tracks(tracks, curation)
        blocked_genres = list(curation.blocked_genres)
    if not tracks:
        if apply_curation:
            raise HTTPException(
                status_code=400,
                detail=f"curation removed every track ({len(dropped)}); loosen curation.yaml",
            )
        raise HTTPException(status_code=400, detail="the playlist has no usable rows")

    out_dir = output_dir.strip() or str(DEFAULT_OUTPUT)
    config = JobConfig(
        tracks=tracks,
        source_dir=source_dir.strip(),
        output_dir=out_dir,
        preset_id=preset_id,
        preset_override=override,
        audio_spec=audio_spec,
        enable_download=enable_download,
        dedupe=dedupe,
        transfer_to_usb=transfer_to_usb,
        usb_device=usb_device.strip() or None,
        rotate_ip=rotate_ip,
        cookies=_cookies_setting(),
        usb_max_songs=memory.max_songs,
        usb_exclusion=_exclusion_for,
        metadata=metadata_enabled(),
        apply_curation=apply_curation,
        blocked_genres=blocked_genres,
        curated_out=len(dropped),
    )
    job = manager.create(config, on_finish=_record_drive_job)
    manager.start(job)
    return {
        "job_id": job.id,
        "summary": result.summary(),
        "output_dir": out_dir,
        "audio": audio_spec,
        "curation": _curation_response(apply_curation, dropped, blocked_genres, curation),
    }


@app.get("/api/jobs")
async def list_jobs() -> dict:
    jobs = [
        {**j.summary(), "created_at": j.created_at}
        for j in sorted(manager.jobs.values(), key=lambda x: x.created_at, reverse=True)
    ]
    return {"jobs": jobs}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    return job.to_status_dict()


@app.post("/api/jobs/{job_id}/halt")
async def halt_job(job_id: str) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    job.status = "halted"
    return {"job_id": job.id, "status": job.status}


@app.get("/api/jobs/{job_id}/report")
async def job_report(job_id: str):
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    path = Path(job.config.output_dir) / "report.csv"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Report not ready yet")
    return FileResponse(str(path), media_type="text/csv", filename="report.csv")


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str):
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    queue = job.events

    async def event_generator():
        assert queue is not None
        while True:
            event = await queue.get()
            # No explicit event name: everything arrives through the browser's
            # default `message` handler, and the payload carries its own `type`.
            yield {"data": json.dumps(event)}
            if event.get("type") in ("done", "error"):
                break

    return EventSourceResponse(event_generator())
