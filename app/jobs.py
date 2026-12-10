"""In-memory job manager: runs the pipeline and streams progress via SSE queues."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from engine import library
from engine.dedupe import SongIndex
from engine.enrich import MetadataLookup, genre_blocked
from engine.models import Track, TrackResult
from engine.organizer import relative_path, write_report
from engine.pipeline import process_track
from engine.presets import Preset, get_preset
from engine.resolver import Resolver
from engine.transfer import (
    MAX_FILES,
    MAX_FOLDERS,
    MAX_PER_FOLDER,
    DiscWriter,
)
from engine.usb import resolve_usb_root
from engine.vlc_library import refresh as refresh_vlc_library
from engine.vpn import VpnController


@dataclass
class JobConfig:
    tracks: List[Track]
    source_dir: str
    output_dir: str
    preset_id: str
    enable_download: bool = True
    skip_existing: bool = True
    dedupe: bool = True
    transfer_to_usb: bool = True
    usb_device: Optional[str] = None
    rotate_ip: bool = False
    # Browser name (e.g. "firefox") or cookie-file path; age-restricted videos
    # need a signed-in session, and cookies are the only thing that provides it.
    cookies: Optional[str] = None
    # Retry mode: accept a matching user upload when no official source exists.
    allow_user_uploads: bool = False
    # Songs per drive for the live copy, and a hook that returns the song keys
    # already delivered to *other* drives (the persistent memory switch).
    usb_max_songs: int = MAX_FILES
    usb_exclusion: Optional[Callable[[str], Set[str]]] = None
    # Online metadata (explicit rating + genre). Off makes the job fully
    # offline-safe; on lets the house filter and explicit tagging work.
    metadata: bool = True
    # Curation is all-or-nothing. When this is False the job applies NO curation
    # rule — not even a blocked_genres list a caller forgot to clear — so every
    # row of the playlist is processed. See JobConfig.apply_curation callers.
    apply_curation: bool = True
    blocked_genres: List[str] = field(default_factory=list)
    # How many rows the playlist curation rules removed before the job started.
    curated_out: int = 0
    # A quality selection built by engine.audio_quality.build_preset (codec,
    # bitrate, sample rate). When set it wins over preset_id, which only names
    # the fallback so the job is still self-describing.
    preset_override: Optional[Preset] = None
    # Flat summary of the quality actually used, reported to the UI verbatim.
    audio_spec: Optional[dict] = None


@dataclass
class Job:
    id: str
    config: JobConfig
    status: str = "queued"  # queued | running | completed | failed
    results: List[TrackResult] = field(default_factory=list)
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    events: Optional[asyncio.Queue] = field(default=None, repr=False)
    on_finish: Optional[Callable[["Job"], None]] = field(default=None, repr=False)
    usb_root: Optional[str] = None
    # Result of the VLC media-library refresh (None until the job finishes).
    vlc: Optional[dict] = None

    def summary(self) -> dict:
        completed = sum(1 for r in self.results if r.status == "completed")
        duplicates = sum(1 for r in self.results if r.status == "duplicate")
        filtered = sum(1 for r in self.results if r.status == "filtered")
        failed = sum(1 for r in self.results if r.status == "failed")
        skipped = sum(1 for r in self.results if r.status == "skipped")
        failures = [
            {"row_index": r.row_index, "label": r.label, "error": r.error}
            for r in self.results
            if r.status == "failed"
        ]
        return {
            "job_id": self.id,
            "status": self.status,
            "total": len(self.config.tracks),
            "processed": len(self.results),
            "completed": completed,
            "duplicates": duplicates,
            "filtered": filtered,
            "skipped": skipped,
            "curated_out": self.config.curated_out,
            # Report curation exactly as it ran: with the toggle off there is no
            # active blocked list and no row was filtered by curation.
            "curation": {
                "applied": self.config.apply_curation,
                "blocked_genres": (
                    list(self.config.blocked_genres) if self.config.apply_curation else []
                ),
                "curated_out": self.config.curated_out,
            },
            # Every unresolved track is reported with its reason; one bad row
            # never aborts the run, so this is the honest measure of what the
            # library is still missing.
            "failed": failed,
            "unresolved": failed,
            "failures": failures,
            "partial": failed > 0,
            "error": self.error,
            # VLC refresh outcome, so the UI can report what happened to the
            # media library (or why it was left alone). None while a job runs.
            "vlc": self.vlc,
        }

    def to_status_dict(self) -> dict:
        d = self.summary()
        d["preset"] = self.config.preset_id
        d["audio"] = self.config.audio_spec
        d["results"] = [r.to_dict() for r in self.results]
        return d


class JobManager:
    def __init__(self) -> None:
        self.jobs: Dict[str, Job] = {}

    def create(self, config: JobConfig, on_finish: Optional[Callable] = None) -> Job:
        job = Job(
            id=uuid.uuid4().hex[:12],
            config=config,
            events=asyncio.Queue(),
            on_finish=on_finish,
        )
        self.jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def start(self, job: Job) -> None:
        asyncio.create_task(self._run(job))

    async def _run(self, job: Job) -> None:
        assert job.events is not None
        job.status = "running"
        total = len(job.config.tracks)
        usb_root = None
        if job.config.transfer_to_usb:
            # auto_mount=True: a plugged-in but unmounted stick would otherwise
            # make every track silently skip the USB copy for the whole job.
            usb_root = await asyncio.to_thread(
                resolve_usb_root, job.config.usb_device, True
            )
            job.usb_root = usb_root
        await job.events.put(
            {"type": "start", "total": total, "job_id": job.id, "usb_root": usb_root}
        )

        # Conversion and USB copying are a producer/consumer pair: conversion
        # never waits for the drive, and one writer task drains the finished
        # files in order so the stick only ever sees a single write at a time.
        transfer_queue: Optional[asyncio.Queue] = None
        transfer_task: Optional[asyncio.Task] = None
        if usb_root:
            # The writer indexes the drive once, so a song that is already on the
            # stick is never copied again — no artist-tree duplicates, no overflow.
            try:
                excluded = (
                    job.config.usb_exclusion(usb_root)
                    if job.config.usb_exclusion is not None
                    else set()
                )
            except Exception:  # noqa: BLE001 - memory must never block a run
                excluded = set()
            writer = await asyncio.to_thread(
                DiscWriter,
                usb_root,
                job.config.output_dir,
                job.config.usb_max_songs,
                MAX_PER_FOLDER,
                MAX_FOLDERS,
                excluded,
            )
            transfer_queue = asyncio.Queue()
            transfer_task = asyncio.create_task(
                self._drain_transfers(job, transfer_queue, writer)
            )

        # Tunnels opened for this job are torn down when it ends, on every path
        # (success, error, or halt): otherwise the app's own WireGuard connection
        # stays up and leaves the machine on a datacenter IP after the job.
        rotator: Optional[VpnController] = None
        try:
            output_root = Path(job.config.output_dir)
            output_root.mkdir(parents=True, exist_ok=True)
            # A user-chosen quality setting wins over the named preset; the
            # named preset is only the fallback when no override was supplied.
            preset = job.config.preset_override or get_preset(job.config.preset_id)
            rotator = VpnController() if job.config.rotate_ip else None
            resolver = Resolver(
                source_dir=job.config.source_dir or None,
                enable_download=job.config.enable_download,
                rotator=rotator,
                cookies=job.config.cookies,
                allow_user_uploads=job.config.allow_user_uploads,
            )
            # One canonical file per song, seeded from what is already on disk so
            # a re-run (or a playlist with the same song twice) never adds another
            # copy of a song that is already in the output tree.  The pipeline
            # consults this index before encoding anything, so a second run of the
            # same batch creates zero new files.  With the dedupe switch off an
            # empty index is handed over: the pipeline still checks it first, but
            # nothing is treated as an existing copy.
            index = (
                await asyncio.to_thread(SongIndex().scan, output_root)
                if job.config.dedupe
                else SongIndex()
            )
            # Online metadata (explicit rating + genre) is looked up once per
            # song and cached; it either fills an advisory rating the CSV did
            # not carry or drops a blocked genre such as house.
            lookup = MetadataLookup(enabled=job.config.metadata) if job.config.metadata else None

            async def convert_one(track: Track) -> TrackResult:
                """Convert one row; raises on unexpected errors (handled below)."""
                # Re-runs should not re-download/re-encode tracks that are already
                # in the output tree; they are still queued for the USB copy.
                if job.config.skip_existing:
                    existing = output_root / relative_path(track, preset)
                    if existing.is_file():
                        return TrackResult(
                            row_index=track.row_index,
                            label=track.label(),
                            status="skipped",
                            output_path=str(existing),
                            provenance="existing",
                            confidence=1.0,
                            explicit=track.explicit,
                        )

                if lookup is not None:
                    metadata = None
                    try:
                        metadata = await asyncio.to_thread(lookup.lookup_track, track)
                    except Exception:  # noqa: BLE001 - enrichment is optional
                        metadata = None
                    if metadata is not None:
                        if job.config.apply_curation and genre_blocked(
                            metadata.genres, job.config.blocked_genres
                        ):
                            return TrackResult(
                                row_index=track.row_index,
                                label=track.label(),
                                status="filtered",
                                error="genre: " + ", ".join(metadata.genres),
                                explicit=track.explicit,
                            )
                        # The CSV's own rating always wins; metadata only fills
                        # in what the export did not state.
                        if track.explicit is None and metadata.explicit is not None:
                            track = replace(track, explicit=metadata.explicit)

                return await asyncio.to_thread(
                    process_track, track, resolver, preset, output_root, None, index
                )

            for index_, track in enumerate(job.config.tracks, start=1):
                # Respect cancellation/halt.
                if job.status == "halted":
                    break
                # One bad row must never abort the run: whatever goes wrong is
                # recorded as that row's failure, with its reason, and the loop
                # moves on to the next track.
                try:
                    result = await convert_one(track)
                except Exception as exc:  # noqa: BLE001 - keep converting the batch
                    result = TrackResult(
                        row_index=track.row_index,
                        label=track.label(),
                        status="failed",
                        error=f"{type(exc).__name__}: {exc}",
                        explicit=track.explicit,
                    )
                job.results.append(result)
                if (
                    transfer_queue is not None
                    and result.status in ("completed", "duplicate", "skipped")
                    and result.output_path
                ):
                    await transfer_queue.put(result)
                await job.events.put(
                    {
                        "type": "progress",
                        "index": index_,
                        "total": total,
                        "queued": transfer_queue.qsize() if transfer_queue else 0,
                        "result": result.to_dict(),
                    }
                )

            if lookup is not None:
                await asyncio.to_thread(lookup.flush)

            if transfer_queue is not None:
                await transfer_queue.join()
                await transfer_queue.put(None)  # stop the writer
            if transfer_task is not None:
                await transfer_task

            was_halted = job.status == "halted"
            report_paths = write_report(job.results, output_root)

            # Only files this job actually wrote belong in VLC's library: a
            # duplicate or skipped row already has its own entry (or is already
            # there), and re-adding it would be wrong.  The refresh is best
            # effort and never changes the job's outcome.  Keep the job
            # "running" until it is recorded so a status poll cannot observe
            # "completed" with `vlc` still unset.
            written_paths = [
                result.output_path
                for result in job.results
                if result.status == "completed" and result.output_path
            ]
            try:
                job.vlc = await asyncio.to_thread(refresh_vlc_library, written_paths)
            except Exception as exc:  # noqa: BLE001 - VLC must never fail a job
                job.vlc = {
                    "updated": False,
                    "added": 0,
                    "reason": f"{type(exc).__name__}: {exc}",
                }

            if not was_halted:
                job.status = "completed"
            job.finished_at = time.time()
            warning = None
            if preset.max_files_warn:
                file_count = sum(1 for p in output_root.rglob("*") if p.is_file())
                if file_count > preset.max_files_warn:
                    warning = (
                        f"{file_count} files in the output exceed this preset's "
                        f"recommended {preset.max_files_warn}-file limit for a single USB drive"
                    )

            await job.events.put(
                {
                    "type": "done",
                    "job_id": job.id,
                    "halted": was_halted,
                    "warning": warning,
                    "summary": job.summary(),
                    "vlc": job.vlc,
                    "report": report_paths,
                }
            )
        except Exception as exc:  # noqa: BLE001
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            job.finished_at = time.time()
            await job.events.put({"type": "error", "job_id": job.id, "error": job.error})
        finally:
            if rotator is not None:
                try:
                    # Blocking nmcli calls: keep them off the event loop. A
                    # disconnect failure must never change the job's outcome.
                    await asyncio.to_thread(rotator.disconnect)
                except Exception:  # noqa: BLE001 - cleanup is best effort
                    pass
            if job.on_finish is not None:
                try:
                    await asyncio.to_thread(job.on_finish, job)
                except Exception:  # noqa: BLE001 - a stale hook must not fail the job
                    pass
            # The output folder just changed, so the library search index for it
            # is stale. Best effort: a cache miss must never fail a job.
            try:
                await asyncio.to_thread(library.invalidate, job.config.output_dir)
            except Exception:  # noqa: BLE001 - cache invalidation is optional
                pass

    async def _drain_transfers(
        self,
        job: Job,
        queue: "asyncio.Queue",
        writer: DiscWriter,
    ) -> None:
        """Single writer: add queued songs to the drive one at a time, in order.

        The writer refuses songs that are already on the drive (by song identity,
        not file name), songs remembered from other drives, and anything beyond
        the per-drive song cap — so a running job can no longer pile duplicates
        into artist folders.
        """
        while True:
            result = await queue.get()
            try:
                if result is None:
                    return
                if not result.output_path:
                    continue
                try:
                    status, dest = await asyncio.to_thread(writer.add, result.output_path)
                except Exception as exc:  # noqa: BLE001 - one bad copy must not stop the job
                    result.usb_error = f"{type(exc).__name__}: {exc}"
                else:
                    if dest is not None:
                        result.usb_path = str(dest)
                    if status == "copied":
                        result.usb_path = str(dest)
                if job.events is not None:
                    await job.events.put(
                        {
                            "type": "transfer",
                            "queued": queue.qsize(),
                            "remaining": writer.remaining,
                            "result": result.to_dict(),
                        }
                    )
            finally:
                queue.task_done()
