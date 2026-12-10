import csv
from pathlib import Path

from engine.curate import build_manifest, compute_remaining, load_config


def _write_csv(path: Path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "name", "artist", "album"])
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def test_build_manifest_filters_banned_and_keywords(tmp_path):
    csv_path = tmp_path / "playlist.csv"
    _write_csv(
        csv_path,
        [
            {"id": "1", "name": "A.D.H.D", "artist": "Kendrick Lamar", "album": "Section.80"},
            {"id": "2", "name": "Club Mix Thing", "artist": "Some DJ", "album": "Extended Mix"},
            {"id": "3", "name": "Banned Song", "artist": "Banned Artist", "album": "X"},
        ],
    )
    config = load_config(path=tmp_path / "missing.yaml")
    config.banned_artists = {"banned artist"}

    result = build_manifest(csv_path, tmp_path / "manifests", config)

    assert result["source_tracks"] == 3
    assert result["kept"] == 1
    assert result["dropped"] == 2
    manifest = Path(result["manifest"]).read_text(encoding="utf-8")
    assert "Kendrick Lamar - A.D.H.D" in manifest
    assert "Club Mix Thing" not in manifest
    assert "Banned Song" not in manifest


def test_compute_remaining_matches_disk(tmp_path):
    csv_path = tmp_path / "playlist.csv"
    _write_csv(
        csv_path,
        [
            {"id": "1", "name": "A.D.H.D", "artist": "Kendrick Lamar", "album": "Section.80"},
            {"id": "2", "name": "Missing Song", "artist": "Nobody", "album": "Nowhere"},
        ],
    )
    music = tmp_path / "Music"
    (music / "Kendrick Lamar").mkdir(parents=True)
    (music / "Kendrick Lamar" / "A.D.H.D.m4a").write_bytes(b"x" * 10)

    result = compute_remaining(
        csv_path, music, tmp_path / "manifests", load_config(path=tmp_path / "missing.yaml")
    )

    assert result["kept"] == 2
    assert result["disk_files"] == 1
    assert result["matched"] == 1
    assert result["remaining"] == 1
    remaining = Path(result["remaining_file"]).read_text(encoding="utf-8")
    assert "Nobody - Missing Song" in remaining
    assert "A.D.H.D" not in remaining


def test_api_curate_manifest(client, tmp_path):
    csv_path = tmp_path / "playlist.csv"
    _write_csv(csv_path, [{"id": "1", "name": "Song", "artist": "Artist", "album": "A"}])
    resp = client.post(
        "/api/curate",
        json={"stage": "manifest", "csv_path": str(csv_path), "manifest_dir": str(tmp_path / "m")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stage"] == "manifest"
    assert body["result"]["kept"] == 1


def test_build_manifest_accepts_plain_manifest(tmp_path):
    manifest = tmp_path / "manifest.txt"
    manifest.write_text(
        "Kendrick Lamar - A.D.H.D\n"
        "Nelly - Air Force Ones (feat. Murphy Lee, Ali & Kyjuan)\n",
        encoding="utf-8",
    )
    result = build_manifest(manifest, tmp_path / "out", load_config(path=tmp_path / "missing.yaml"))
    assert result["source_tracks"] == 2
    assert result["kept"] == 2
    assert result["dropped"] == 0
