#!/usr/bin/env python3
"""Finish the MusicSaver library: download every missing manifest track.

The manifest (`/home/john/spotdl/manifest_final.txt` by default) is the source
of truth.  Tracks already present in the output tree are skipped, tracks named in
the exclusion file are never downloaded, and the job is resumable: re-running it
after an interruption only processes what is still missing.

Usage
-----
    .venv/bin/python scripts/finish_library.py --dry-run
    .venv/bin/python scripts/finish_library.py

Options
-------
--manifest PATH     manifest of "Artist - Title" lines (default manifest_final.txt)
--output PATH       library tree to complete (default output/library-v2)
--exclude PATH      exclusion list, "Artist - Title" lines (default none)
--limit N           process only the first N missing tracks (pilot / smoke test)
--source-dir PATH   optional local audio source for the resolver
--cookies VALUE     browser profile or cookie file for age-gated videos
                    (default: $MUSICSAVER_COOKIES, else $MUSICSAVER_COOKIES_BROWSER,
                    else "firefox" — same default as the web app)
--genre-filter      drop catalogue-identified house/techno at download time
--dry-run           report what would be downloaded; change nothing
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.jobs import JobConfig, JobManager  # noqa: E402
from engine.curate import read_manifest  # noqa: E402
from engine.dedupe import SongIndex, song_key  # noqa: E402

DEFAULT_MANIFEST = Path("/home/john/spotdl/manifest_final.txt")
DEFAULT_OUTPUT = ROOT / "output" / "library-v2"
DEFAULT_PRESET = "acura-tsx-2011"
DEFAULT_COOKIES_BROWSER = "firefox"


def cookies_setting(override: str = "") -> str:
    """Cookies used for age-restricted videos (mirrors the web app default)."""
    return (
        override.strip()
        or os.environ.get("MUSICSAVER_COOKIES", "").strip()
        or os.environ.get("MUSICSAVER_COOKIES_BROWSER", "").strip()
        or DEFAULT_COOKIES_BROWSER
    )


def read_labels(path: Path) -> list[tuple[str, str]]:
    """Read "Artist - Title" lines; ignored comments/blanks; tolerant of prefixes."""
    labels: list[tuple[str, str]] = []
    if not path or not path.is_file():
        return labels
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):  # [UNWANTED SINGLE/HOUSE] Artist - Title
            line = line.split("]", 1)[-1].strip()
        if " - " not in line:
            continue
        artist, title = line.split(" - ", 1)
        if artist.strip() and title.strip():
            labels.append((artist.strip(), title.strip()))
    return labels


def build_plan(args: argparse.Namespace) -> dict:
    manifest = Path(args.manifest)
    output = Path(args.output)
    tracks = read_manifest(manifest)

    excluded_keys: dict[str, str] = {}
    exclusion_source = ""
    if args.exclude:
        exclusion_source = str(Path(args.exclude))
        for artist, title in read_labels(Path(args.exclude)):
            excluded_keys[song_key(artist, title)] = f"{artist} - {title}"

    index = SongIndex().scan(output) if output.is_dir() else SongIndex()

    excluded: list[dict] = []
    present: list[dict] = []
    missing = []
    for track in tracks:
        key = song_key(track.artist, track.title)
        if key in excluded_keys:
            excluded.append({"label": track.label(), "reason": "excluded house"})
            continue
        if index.find(key) is not None:
            present.append({"label": track.label()})
            continue
        missing.append(track)

    if args.limit and args.limit > 0:
        missing = missing[: args.limit]

    return {
        "manifest": str(manifest),
        "output": str(output),
        "exclusion_source": exclusion_source,
        "manifest_tracks": len(tracks),
        "already_present": len(present),
        "excluded": len(excluded),
        "missing": len(missing),
        "excluded_tracks": excluded,
        "tracks": missing,
    }


async def run_job(args: argparse.Namespace, plan: dict) -> int:
    output = Path(args.output)
    log_dir = output / ".logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    config = JobConfig(
        tracks=plan["tracks"],
        source_dir=args.source_dir or "",
        output_dir=str(output),
        preset_id=args.preset,
        enable_download=True,
        dedupe=True,
        skip_existing=True,
        transfer_to_usb=False,
        metadata=True,
        cookies=cookies_setting(args.cookies),
        allow_user_uploads=bool(args.allow_user_uploads),
        apply_curation=bool(args.genre_filter),
        blocked_genres=["house", "techno"] if args.genre_filter else [],
    )
    manager = JobManager()
    job = manager.create(config)
    print(
        f"finish: {len(plan['tracks'])} missing of {plan['manifest_tracks']} manifest "
        f"tracks; {plan['already_present']} already present; {plan['excluded']} excluded",
        flush=True,
    )
    manager.start(job)

    started = time.time()
    last_processed = -1
    try:
        while job.status in {"queued", "running"}:
            await asyncio.sleep(5)
            processed = len(job.results)
            if processed != last_processed:
                done = sum(1 for r in job.results if r.status == "completed")
                dups = sum(1 for r in job.results if r.status == "duplicate")
                failed = sum(1 for r in job.results if r.status == "failed")
                filtered = sum(1 for r in job.results if r.status == "filtered")
                rate = processed / max(1.0, time.time() - started) * 3600
                print(
                    f"[{time.strftime('%H:%M:%S')}] {processed}/{len(plan['tracks'])} "
                    f"done={done} dup={dups} filtered={filtered} failed={failed} "
                    f"({rate:.0f}/h)",
                    flush=True,
                )
                last_processed = processed
    except KeyboardInterrupt:
        job.status = "halted"
        print("halted by user; re-run the same command to resume", flush=True)

    await asyncio.sleep(1)
    summary = job.summary()
    failed_rows = [
        {"label": r.label, "error": r.error}
        for r in job.results
        if r.status in {"failed", "filtered"}
    ]
    audit = {
        "started_at": started,
        "finished_at": time.time(),
        "status": job.status,
        "manifest_tracks": plan["manifest_tracks"],
        "already_present": plan["already_present"],
        "excluded": plan["excluded"],
        "queued": len(plan["tracks"]),
        "processed": summary["processed"],
        "completed": summary["completed"],
        "duplicates": summary["duplicates"],
        "filtered": summary["filtered"],
        "skipped": summary["skipped"],
        "failed": summary["failed"],
        "failures": failed_rows,
        "error": job.error,
    }
    audit_path = log_dir / "finish-audit.json"
    audit_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: audit[k] for k in audit if k not in {"failures", "started_at", "finished_at"}}, indent=1), flush=True)
    print(f"audit: {audit_path}", flush=True)
    if job.status == "failed":
        print(f"job failed: {job.error}", file=sys.stderr, flush=True)
        return 2
    return 0 if summary["failed"] == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--exclude", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--source-dir", default="")
    parser.add_argument("--preset", default=DEFAULT_PRESET)
    parser.add_argument("--cookies", default="")
    parser.add_argument("--allow-user-uploads", action="store_true")
    parser.add_argument("--genre-filter", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not Path(args.manifest).is_file():
        print(f"manifest not found: {args.manifest}", file=sys.stderr)
        return 2
    plan = build_plan(args)
    if args.dry_run:
        print(json.dumps({k: v for k, v in plan.items() if k not in {"tracks", "excluded_tracks"}}, indent=1))
        for row in plan["excluded_tracks"][:400]:
            print("EXCLUDED:", row["label"])
        return 0
    return asyncio.run(run_job(args, plan))


if __name__ == "__main__":
    raise SystemExit(main())
