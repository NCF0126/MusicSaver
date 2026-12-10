import json
from pathlib import Path

from engine import transfer


def _make_tree(root: Path, names):
    for name in names:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode() * 10)


def test_output_files_filters_audio(tmp_path):
    out = tmp_path / "out"
    _make_tree(out, ["Artist/Album/01 - Song.mp3", "Artist/Album/cover.jpg", "report.csv"])
    files = transfer.output_files(out)
    assert [f.name for f in files] == ["01 - Song.mp3"]


def test_copy_one_mirrors_tree_and_leaves_no_part(tmp_path):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    _make_tree(out, ["Artist/Album/01 - Song.mp3"])
    src = out / "Artist/Album/01 - Song.mp3"
    dest = transfer.copy_one(src, out, usb, settle_seconds=0)
    assert dest == usb / "Artist/Album/01 - Song.mp3"
    assert dest.read_bytes() == src.read_bytes()
    assert not list(usb.rglob("*.part"))


def test_iter_transfer_copies_sequentially_then_skips(tmp_path):
    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    _make_tree(out, ["A/1.mp3", "A/2.m4a", "B/3.flac", "A/cover.jpg"])

    events = list(transfer.iter_transfer(out, usb))
    files = [e for e in events if e["type"] == "file"]
    assert len(files) == 3
    assert all(e["status"] == "copied" for e in files)
    # Indices are monotonic: one file at a time, in order.
    assert [e["index"] for e in files] == [1, 2, 3]
    done = events[-1]
    assert done["type"] == "done" and done["copied"] == 3 and done["skipped"] == 0

    # A second sweep skips everything already present with the same size.
    events2 = list(transfer.iter_transfer(out, usb))
    files2 = [e for e in events2 if e["type"] == "file"]
    assert all(e["status"] == "skipped" for e in files2)
    assert events2[-1]["skipped"] == 3


def test_api_usb_transfer_stream(client, monkeypatch, tmp_path):
    import app.main as main

    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    (out / "A").mkdir(parents=True)
    (out / "A" / "1.mp3").write_bytes(b"x" * 100)

    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    resp = client.post("/api/usb/transfer", json={"output_dir": str(out), "layout": "mirror"})
    assert resp.status_code == 200

    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert events[0]["type"] == "start"
    assert any(e["type"] == "file" and e["status"] == "copied" for e in events)
    assert (usb / "A" / "1.mp3").is_file()


def test_api_usb_transfer_car_layout(client, monkeypatch, tmp_path):
    import app.main as main

    out = tmp_path / "out"
    usb = tmp_path / "usb"
    usb.mkdir()
    (out / "Artist" / "Album").mkdir(parents=True)
    (out / "Artist" / "Album" / "1.mp3").write_bytes(b"x" * 100)

    monkeypatch.setattr(main, "resolve_usb_root", lambda *a, **k: str(usb))
    resp = client.post("/api/usb/transfer", json={"output_dir": str(out)})
    assert resp.status_code == 200

    files = list(usb.rglob("*.mp3"))
    assert len(files) == 1
    assert files[0].parent.name == "Disc 01"
    assert files[0].name == "Artist - 1.mp3"


def test_capacity_report_counts_folders(tmp_path):
    root = tmp_path / "out"
    for i in range(3):
        d = root / f"A{i}" / f"B{i}"
        d.mkdir(parents=True)
        (d / "x.mp3").write_bytes(b"x")
    rep = transfer.capacity_report(root)
    assert rep["files"] == 3
    assert rep["folders"] == 3
    assert rep["violations"] == []


def test_cleanup_parts_only_removes_audio_part_files(tmp_path):
    usb = tmp_path / "usb"
    (usb / "Disc 01").mkdir(parents=True)
    audio_part = usb / "Disc 01" / "Artist - Song.mp3.part"
    cover_part = usb / "Disc 01" / "cover.jpg.part"
    plain_part = usb / "notes.part"
    for path in (audio_part, cover_part, plain_part):
        path.write_bytes(b"partial")

    transfer._cleanup_parts(usb)

    # Only our own interrupted audio copies are removed...
    assert not audio_part.exists()
    # ...never another tool's non-audio temp/backup file.
    assert cover_part.is_file()
    assert plain_part.is_file()
