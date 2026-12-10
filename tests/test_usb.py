import pytest

import engine.usb as usb

FAKE_DRIVE = {
    "device": "/dev/sdz",
    "name": "sdz",
    "size_bytes": 16 * 1024 ** 3,
    "model": "TestStick",
    "vendor": None,
    "removable": True,
    "hotplug": True,
    "transport": "usb",
    "partition_table": "dos",
    "partitions": [
        {
            "device": "/dev/sdz1",
            "name": "sdz1",
            "size_bytes": 16 * 1024 ** 3,
            "fstype": "vfat",
            "label": "ACURA_TSX",
            "fsver": None,
            "mountpoints": [],
            "cluster_bytes": 4096,
            "parttypename": "W95 FAT32 (LBA)",
        }
    ],
    "too_large": False,
    "tsx_ready": True,
    "tsx_reasons": [],
}


def test_sectors_per_cluster():
    assert usb._sectors_per_cluster(512) == 1
    assert usb._sectors_per_cluster(4096) == 8
    assert usb._sectors_per_cluster(32768) == 64


def test_sectors_per_cluster_rejects_bad_value():
    with pytest.raises(usb.UsbError):
        usb._sectors_per_cluster(3000)


def test_format_commands_sequence():
    cmds = usb.format_commands("/dev/sdz", 4096, "ACURA_TSX")
    flat = [" ".join(c) for c in cmds]
    assert any("mklabel msdos" in c for c in flat)
    assert any("mkpart primary fat32 1MiB 100%" in c for c in flat)
    assert any("set 1 lba on" in c for c in flat)
    assert any(c.startswith("mkfs.vfat -F 32 -s 8 -n ACURA_TSX /dev/sdz1") for c in flat)
    # A reset must zero the start of the disk (full-format semantics).
    assert any("count=16" in c for c in flat)


def test_partition_naming_for_mmcblk():
    cmds = usb.format_commands("/dev/mmcblk0", 4096, "ACURA_TSX")
    flat = [" ".join(c) for c in cmds]
    assert any("/dev/mmcblk0p1" in c for c in flat)


def test_evaluate_tsx_ready_and_reasons():
    ready, verified, reasons = usb._evaluate_tsx(FAKE_DRIVE)
    assert ready is True and verified is True and reasons == []

    # Unmounted drive: structurally fine, but the cluster size cannot be read.
    unmounted = dict(FAKE_DRIVE)
    unmounted["partitions"] = [dict(FAKE_DRIVE["partitions"][0], cluster_bytes=None, mountpoints=[])]
    ready, verified, reasons = usb._evaluate_tsx(unmounted)
    assert ready is True and verified is False
    assert any("unverified" in r for r in reasons)

    bad = dict(FAKE_DRIVE)
    bad["partition_table"] = "gpt"
    ready, verified, reasons = usb._evaluate_tsx(bad)
    assert ready is False and verified is False
    assert any("MBR" in r for r in reasons)


def test_assert_safe_rejects_unknown_device(monkeypatch):
    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    with pytest.raises(usb.UsbError):
        usb.assert_safe_to_format("/dev/sdzz")
    with pytest.raises(usb.UsbError):
        usb.assert_safe_to_format("not-a-device")


def test_dry_run_returns_plan(monkeypatch):
    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    result = usb.format_for_tsx("/dev/sdz", dry_run=True)
    assert result["ok"] and result["dry_run"]
    plan = result["plan"]
    assert plan["partition_table"] == "msdos"
    assert plan["filesystem"] == "FAT32"
    assert plan["cluster_bytes"] == 4096
    assert any("mkfs.vfat" in " ".join(c) for c in plan["commands"])


def test_dry_run_rejects_bad_cluster(monkeypatch):
    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    with pytest.raises(usb.UsbError):
        usb.format_for_tsx("/dev/sdz", cluster_bytes=3000, dry_run=True)


def test_dry_run_rejects_bad_label(monkeypatch):
    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    with pytest.raises(usb.UsbError):
        usb.format_for_tsx("/dev/sdz", label="TOO-LONG-LABEL", dry_run=True)


def test_list_usb_drives_parses_lsblk(monkeypatch):
    payload = {
        "blockdevices": [
            {
                "name": "sda",
                "path": "/dev/sda",
                "size": 500 * 1024 ** 3,
                "type": "disk",
                "tran": "sata",
                "rm": False,
                "hotplug": False,
                "model": "Internal",
                "vendor": None,
                "mountpoints": [None],
                "fstype": None,
                "label": None,
                "pttype": "gpt",
                "parttypename": None,
                "children": [],
            },
            {
                "name": "sdz",
                "path": "/dev/sdz",
                "size": 16 * 1024 ** 3,
                "type": "disk",
                "tran": "usb",
                "rm": True,
                "hotplug": True,
                "model": "TestStick",
                "vendor": None,
                "mountpoints": [None],
                "fstype": None,
                "label": None,
                "pttype": "dos",
                "parttypename": None,
                "children": [
                    {
                        "name": "sdz1",
                        "path": "/dev/sdz1",
                        "size": 16 * 1024 ** 3,
                        "type": "part",
                        "fstype": "vfat",
                        "label": "ACURA_TSX",
                        "fsver": None,
                        "mountpoints": [None],
                        "pttype": None,
                        "parttypename": "W95 FAT32 (LBA)",
                    }
                ],
            },
        ]
    }
    monkeypatch.setattr("engine.usb._lsblk_json", lambda: payload)
    monkeypatch.setattr("engine.usb._root_sources", lambda: set())
    drives = usb.list_usb_drives()
    assert len(drives) == 1
    assert drives[0]["device"] == "/dev/sdz"
    assert drives[0]["transport"] == "usb"
    assert drives[0]["tsx_ready"] is True


def test_api_usb_spec(client):
    body = client.get("/api/usb").json()
    assert body["spec"]["filesystem"] == "FAT32"
    assert body["spec"]["cluster_bytes"] == 4096
    assert "drives" in body
    assert "elevation" in body
    assert "can_format" in body["elevation"]


def test_api_usb_format_confirmation_mismatch(client):
    resp = client.post(
        "/api/usb/format",
        json={"device": "/dev/sdz", "confirm": "wrong", "dry_run": True},
    )
    assert resp.status_code == 400


def test_api_usb_format_dry_run(client, monkeypatch):
    monkeypatch.setattr("app.main.list_usb_drives", lambda: [FAKE_DRIVE])
    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    resp = client.post(
        "/api/usb/format",
        json={"device": "/dev/sdz", "confirm": "/dev/sdz", "dry_run": True},
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["dry_run"] is True
    assert result["plan"]["cluster_bytes"] == 4096


def test_elevation_capabilities_sudo(monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr("engine.usb._no_new_privs", lambda: False)
    monkeypatch.setattr("engine.usb._sudo_nopasswd", lambda helper: True)
    monkeypatch.setattr("engine.usb.shutil.which", lambda name: f"/usr/bin/{name}" if name in ("sudo", "pkexec") else None)
    caps = usb.elevation_capabilities()
    assert caps["can_format"] is True
    assert caps["method"] == "sudo"
    assert caps["setup_command"] is None


def test_elevation_capabilities_sandboxed(monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr("engine.usb._no_new_privs", lambda: True)
    monkeypatch.setattr("engine.usb._sudo_nopasswd", lambda helper: False)
    monkeypatch.setattr("engine.usb.shutil.which", lambda name: f"/usr/bin/{name}" if name in ("sudo", "pkexec") else None)
    caps = usb.elevation_capabilities()
    assert caps["can_format"] is False
    assert "sandbox" in caps["reason"].lower()
    assert caps["setup_command"].startswith("sudo ")


def test_auto_method_prefers_sudo(monkeypatch):
    import subprocess

    monkeypatch.setattr("engine.usb.list_usb_drives", lambda: [FAKE_DRIVE])
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr("engine.usb._sudo_nopasswd", lambda helper: True)
    captured = {}

    def fake_run(argv, timeout=1800):
        captured["argv"] = argv
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="DONE", stderr="")

    monkeypatch.setattr("engine.usb._run_root", fake_run)
    result = usb.format_for_tsx("/dev/sdz", dry_run=False)
    assert result["ok"] is True
    assert result["method"] == "sudo"
    assert captured["argv"][:2] == ["sudo", "-n"]
    assert "/dev/sdz" in captured["argv"]
