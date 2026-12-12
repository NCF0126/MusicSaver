"""API-level tests: /api/owned and the manifest/scan union in /api/library/add."""

from __future__ import annotations

import pytest

from engine import owned


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Point every manifest operation at a throwaway state directory."""
    state_dir = tmp_path / "state"
    monkeypatch.setenv("MUSICSAVER_STATE_DIR", str(state_dir))
    return state_dir


@pytest.fixture
def job_manager(monkeypatch):
    """A JobManager whose runner never starts (no download, no conversion)."""
    import app.main as main

    manager = main.JobManager()
    started = []
    monkeypatch.setattr(manager, "start", started.append)
    monkeypatch.setattr(main, "manager", manager)
    return manager, started


def _disk_track(root, artist, title):
    path = root / "All Songs" / artist / f"{title}.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def _row(artist, title):
    return {
        "id": f"test:{artist}:{title}",
        "artist": artist,
        "title": title,
        "album": "",
    }


def test_api_owned_reports_count_and_sources(client, state):
    owned.merge(
        [
            {"artist": "Kendrick Lamar", "title": "wacced out murals"},
            {"artist": "Kendrick Lamar", "title": "squabble up"},
        ],
        "laptop-export",
    )

    body = client.get("/api/owned").json()

    assert body["count"] == 2
    assert body["sources"] == ["laptop-export"]
    assert body["updated_at"] is not None
    assert body["path"] == str(state / "owned.json")


def test_library_add_unions_manifest_with_the_filesystem_scan(
    client, job_manager, monkeypatch, tmp_path
):
    from app.main import _owned_index
    from engine.dedupe import song_key

    import app.main as main

    output = tmp_path / "output"
    monkeypatch.setattr(main, "DEFAULT_OUTPUT", output)

    # A track that exists both on disk and in the manifest, plus one only on
    # disk.  That combination exercises the manifest branch and the scan branch.
    _disk_track(output, "Kendrick Lamar", "wacced out murals")
    _disk_track(output, "Disk Only", "Local Song")
    owned.merge(
        [{"artist": "Kendrick Lamar", "title": "wacced out murals"}],
        "laptop-export",
    )

    # The file and the manifest row resolve to the same song identity.
    disk_key = song_key("Kendrick Lamar", "wacced out murals")
    assert disk_key in _owned_index(output)
    assert disk_key in owned.load().keys

    resp = client.post(
        "/api/library/add",
        json={
            "items": [
                _row("Kendrick Lamar", "wacced out murals"),
                _row("Disk Only", "Local Song"),
            ]
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] == 0
    assert body["job_id"] is None
    assert body["skipped"] == [
        {
            "label": "Kendrick Lamar - wacced out murals",
            "reason": "already owned",
            "source": "manifest",
        },
        {"label": "Disk Only - Local Song", "reason": "already in library"},
    ]
