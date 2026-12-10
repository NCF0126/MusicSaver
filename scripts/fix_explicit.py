#!/usr/bin/env python3
"""Replace clean versions with the explicit album master.

Reads the audit produced by ``scripts/explicit_audit.py``, selects the files
where an explicit release exists but the library copy is not tagged explicit
(or is an untagged import), re-downloads the official album audio for the
explicit release, transcodes it to the car preset, re-tags it with the playlist
artist/title/album, and swaps it in (the old file goes to
``output/quarantine-clean/``).

Run:
    .venv/bin/python scripts/fix_explicit.py --dry-run
    .venv/bin/python scripts/fix_explicit.py --apply [--limit N] [--workers 3]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.download import download_track_info  # noqa: E402
from engine.enrich import TrackMetadata, clean_title  # noqa: E402
from engine.models import Track  # noqa: E402
from engine.presets import DEFAULT_PRESET_ID, load_presets  # noqa: E402
from engine.source import media_duration  # noqa: E402
from engine.tagger import read_explicit, tag_file  # noqa: E402
from engine.transcoder import transcode  # noqa: E402

# Titles that name a specific, deliberately shorter edit: the playlist owner
# saved that edit, so do not replace it with the album master.
_NAMED_EDIT = re.compile(
    r"\b(?:radio\s+(?:edit|mix|version)|single\s+(?:edit|version)|"
    r"7\s*[\"']?\s*mix|club\s+(?:edit|mix)|short\s+(?:edit|version)|\bedit\b)\b",
    re.IGNORECASE,
)


def _key(row: dict) -> str:
    return str(row.get("path") or "")


def select(rows: list[dict], include_tagged_mismatch: bool = False) -> list[tuple[str, dict]]:
    """Return (reason, row) pairs that should be re-acquired."""
    picked = []
    for row in rows:
        if not row.get("explicit_available"):
            continue
        title = str(row.get("title") or "")
        if _NAMED_EDIT.search(title):
            continue
        if not row.get("tag_explicit"):
            picked.append(("clean-or-untagged", row))
        elif include_tagged_mismatch and not row.get("explicit_close"):
            picked.append(("tagged-explicit-but-duration-mismatch", row))
    return picked


def acquire(
    row: dict,
    library: Path,
    staging: Path,
    quarantine: Path,
    preset,
    cookies,
) -> dict:
    rel = _key(row)
    old_path = library / rel
    candidates = row.get("explicit_candidates") or []
    if not old_path.is_file() or not candidates:
        return {"path": rel, "status": "skipped", "reason": "file or candidate missing"}
    best = candidates[0]
    try:
        cat_duration_guess = float(best.get("duration") or 0) or float(row["duration"])
    except (TypeError, ValueError):
        cat_duration_guess = float(row.get("duration") or 0)
    if read_explicit(old_path) is True:
        try:
            current = media_duration(old_path) or 0.0
        except Exception:  # noqa: BLE001
            current = 0.0
        if abs(current - cat_duration_guess) <= max(12.0, 0.06 * cat_duration_guess):
            return {"path": rel, "status": "skipped", "reason": "already explicit"}
    try:
        cat_duration = float(best.get("duration") or 0) or float(row["duration"])
    except (TypeError, ValueError):
        cat_duration = float(row.get("duration") or 0)
    track = Track(
        artist=str(row["artist"]),
        title=str(row["title"]),
        album=str(row.get("album") or ""),
        explicit=True,
    )
    cat = TrackMetadata(
        artist=track.artist,
        title=track.title,
        album=str(best.get("album") or track.album or ""),
        duration=cat_duration,
        explicit=True,
        genres=[],
        source="deezer",
    )
    stage = staging / (re.sub(r"[^A-Za-z0-9]+", "-", rel)[:100] + "-" + hashlib.md5(rel.encode()).hexdigest()[:8])
    try:
        info = download_track_info(track, stage, cookies=cookies, catalogue=cat)
    except Exception as exc:  # noqa: BLE001 - report per track, keep going
        return {"path": rel, "status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
    if not info:
        return {"path": rel, "status": "failed", "reason": "no acceptable candidate"}
    if str(info.get("source_kind")) != "official_audio":
        return {
            "path": rel,
            "status": "skipped",
            "reason": f"not official album audio ({info.get('source_kind')})",
            "candidate": info.get("candidate", {}).get("title"),
        }
    src = Path(info["path"])
    actual = media_duration(src)
    if actual is None or abs(actual - cat_duration) > max(12.0, 0.06 * cat_duration):
        return {"path": rel, "status": "failed", "reason": f"duration {actual} != {cat_duration}"}
    mp3 = stage / "fixed.mp3"
    transcode(src, mp3, preset)
    tag_file(
        mp3,
        title=track.title,
        artist=track.artist,
        album=track.album,
        explicit=True,
    )
    if read_explicit(mp3) is not True:
        return {"path": rel, "status": "failed", "reason": "tagged file has no explicit flag"}
    # swap: quarantine the old file, then install the new one at the same path
    keep = quarantine / rel
    keep.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_path), str(keep))
    try:
        shutil.move(str(mp3), str(old_path))
    except Exception:
        shutil.move(str(keep), str(old_path))  # put the old file back
        raise
    return {
        "path": rel,
        "status": "replaced",
        "old_duration": row.get("duration"),
        "new_duration": round(actual, 1),
        "candidate_title": best.get("title"),
        "candidate_album": best.get("album"),
        "quarantine": str(keep),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--library", default="output/library-v2")
    ap.add_argument("--audit", default="output/library-v2/.logs/explicit-audit.json")
    ap.add_argument("--quarantine", default="output/quarantine-clean")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--include-tagged-mismatch", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--cookies", default="firefox")
    ap.add_argument("--only", default="", help="substring filter on the relative path")
    args = ap.parse_args()

    library = Path(args.library)
    audit = json.loads(Path(args.audit).read_text(encoding="utf-8"))
    picked = select(audit["rows"], args.include_tagged_mismatch)
    if args.only:
        picked = [(r, row) for r, row in picked if args.only.lower() in _key(row).lower()]
    if args.limit:
        picked = picked[: args.limit]
    print(f"selected {len(picked)} tracks")
    for reason, row in picked[:40]:
        print(f"  [{reason}] {row['artist']} - {row['title']}  ({row.get('duration')}s, advisory={row.get('advisory')})")
    if not args.apply:
        return 0

    preset = load_presets()[DEFAULT_PRESET_ID]
    staging = Path(".state/tmp/explicit-fix")
    quarantine = Path(args.quarantine)
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    results = []
    started = time.time()

    def work(item):
        reason, row = item
        try:
            out = acquire(row, library, staging, quarantine, preset, args.cookies or None)
        except Exception as exc:  # noqa: BLE001 - keep the batch alive
            out = {"path": _key(row), "status": "failed", "reason": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-500:]}
        out["reason_group"] = reason
        print(f"[{len(results) + 1}/{len(picked)}] {out['status']:9} {out['path']}  {out.get('reason', '')}", flush=True)
        results.append(out)
        return out

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(work, picked))

    summary = {
        "started_at": started,
        "finished_at": time.time(),
        "selected": len(picked),
        "replaced": sum(1 for r in results if r["status"] == "replaced"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
    }
    out_path = library / ".logs" / f"explicit-fix-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out_path.write_text(json.dumps({"summary": summary, "rows": results}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    print("log:", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
