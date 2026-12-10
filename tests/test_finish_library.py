"""Tests for scripts/finish_library.py planning (no network, no audio)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "finish_library", ROOT / "scripts" / "finish_library.py"
)
finish = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(finish)


def _args(tmp_path: Path, manifest: Path, exclude: Path | None = None, limit: int = 0):
    return SimpleNamespace(
        manifest=str(manifest),
        output=str(tmp_path / "lib"),
        exclude=str(exclude) if exclude else "",
        limit=limit,
    )


def test_read_labels_skips_comments_and_strips_prefix(tmp_path: Path) -> None:
    path = tmp_path / "exclude.txt"
    path.write_text(
        "# comment\n\n[UNWANTED SINGLE/HOUSE] Yere - Im Ballin\nKassian - Ritz\n",
        encoding="utf-8",
    )
    assert finish.read_labels(path) == [("Yere", "Im Ballin"), ("Kassian", "Ritz")]


def test_build_plan_excludes_matching_songs_and_respects_limit(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.txt"
    manifest.write_text(
        "Kendrick Lamar - A.D.H.D\nYere - Im Ballin\nKassian - Ritz\n", encoding="utf-8"
    )
    exclude = tmp_path / "exclude.txt"
    exclude.write_text("yere - im ballin\n", encoding="utf-8")

    plan = finish.build_plan(_args(tmp_path, manifest, exclude))
    assert plan["manifest_tracks"] == 3
    assert plan["excluded"] == 1
    assert plan["missing"] == 2
    assert [t.label() for t in plan["tracks"]] == [
        "Kendrick Lamar - A.D.H.D",
        "Kassian - Ritz",
    ]

    limited = finish.build_plan(_args(tmp_path, manifest, exclude, limit=1))
    assert limited["missing"] == 1
    assert limited["tracks"][0].label() == "Kendrick Lamar - A.D.H.D"


def test_build_plan_counts_existing_library_files(tmp_path: Path) -> None:
    pytest.importorskip("mutagen")
    manifest = tmp_path / "manifest.txt"
    manifest.write_text("Artist - Song\n", encoding="utf-8")
    lib = tmp_path / "lib"
    lib.mkdir()
    # A file with matching path identity is enough for SongIndex to index it.
    (lib / "Artist - Song.mp3").write_bytes(b"")

    plan = finish.build_plan(_args(tmp_path, manifest))
    assert plan["already_present"] == 1
    assert plan["missing"] == 0
