from pathlib import Path

from engine.vpn import CONNECTION_PREFIX, VpnController, find_configs


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeNM:
    """A tiny stateful stand-in for `nmcli`."""

    def __init__(self, conns=None):
        self.conns = [dict(c) for c in (conns or [])]
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("-t", "-f", "NAME,UUID,TYPE,STATE", "connection", "show"):
            out = "\n".join(
                f'{c["name"]}:{c["uuid"]}:{c["type"]}:{c["state"]}' for c in self.conns
            )
            return Proc(0, out)
        if args[:2] == ("connection", "import"):
            iface = Path(args[-1]).stem
            self.conns.append(
                {"name": iface, "uuid": f"u-{iface}", "type": "wireguard", "state": "disconnected"}
            )
            return Proc(0)
        if args[:2] == ("connection", "modify"):
            old = args[2]
            new = args[4]
            for conn in self.conns:
                if conn["name"] == old:
                    conn["name"] = new
            return Proc(0)
        if args[:2] == ("connection", "up"):
            for conn in self.conns:
                if conn["uuid"] == args[2]:
                    conn["state"] = "activated"
            return Proc(0)
        if args[:2] == ("connection", "down"):
            for conn in self.conns:
                if conn["uuid"] == args[2]:
                    conn["state"] = "disconnected"
            return Proc(0)
        return Proc(0)


def test_find_configs_ignores_other_files(tmp_path):
    (tmp_path / "one.conf").write_text("[Interface]\n")
    (tmp_path / "two.conf").write_text("[Interface]\n")
    (tmp_path / ".hidden.conf").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    assert [p.name for p in find_configs(tmp_path)] == ["one.conf", "two.conf"]


def test_status_unavailable_without_connections(tmp_path):
    controller = VpnController(config_dir=tmp_path, runner=FakeNM(), ip_getter=lambda: None)
    status = controller.status()
    assert status["available"] is False
    assert status["config_count"] == 0
    assert status["backend"] == "networkmanager"


def test_rotate_requires_connections(tmp_path):
    controller = VpnController(config_dir=tmp_path, runner=FakeNM(), ip_getter=lambda: None)
    assert controller.rotate() is False
    assert "No imported" in (controller.status()["last_error"] or "")


def test_import_configs_is_idempotent(tmp_path):
    (tmp_path / "alpha.conf").write_text("[Interface]\nPrivateKey = x\n")
    (tmp_path / "beta.conf").write_text("[Interface]\nPrivateKey = y\n")
    fake = FakeNM()
    controller = VpnController(config_dir=tmp_path, runner=fake, ip_getter=lambda: "1.1.1.1")

    first = controller.import_configs()
    assert first["imported"] == 2
    assert first["skipped"] == 0
    names = [c["name"] for c in controller.wireguard_connections()]
    assert names == [CONNECTION_PREFIX + "alpha", CONNECTION_PREFIX + "beta"]

    # Every import must disable autoconnect so the tunnel never grabs the route.
    modify_calls = [a for a in fake.calls if a[:2] == ("connection", "modify")]
    assert modify_calls
    assert all("connection.autoconnect" in a and "no" in a for a in modify_calls)

    second = controller.import_configs()
    assert second["imported"] == 0
    assert second["skipped"] == 2


def test_import_skips_duplicate_content(tmp_path):
    (tmp_path / "one.conf").write_text("[Interface]\nPrivateKey = same\n")
    (tmp_path / "two.conf").write_text("[Interface]\nPrivateKey = same\n")
    fake = FakeNM()
    controller = VpnController(config_dir=tmp_path, runner=fake, ip_getter=lambda: "1.1.1.1")
    result = controller.import_configs()
    assert result["imported"] == 1
    assert result["skipped"] == 1


def test_rotate_cycles_its_own_connections(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "activated"},
            {"name": CONNECTION_PREFIX + "b", "uuid": "u-b", "type": "wireguard", "state": "disconnected"},
        ]
    )
    ips = iter(["1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"])
    controller = VpnController(
        config_dir=tmp_path,
        runner=fake,
        ip_getter=lambda: next(ips, "9.9.9.9"),
        poll_seconds=0,
        poll_attempts=1,
    )

    assert controller.rotate() is True
    assert ("connection", "up", "u-a") in fake.calls
    assert controller.status()["current_config"] == CONNECTION_PREFIX + "a"

    fake.calls.clear()
    assert controller.rotate() is True
    # brings the new tunnel up first, then retires the previous one
    assert ("connection", "up", "u-b") in fake.calls
    assert ("connection", "down", "u-a") in fake.calls


def test_rotate_refuses_foreign_vpn(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "disconnected"},
            {"name": "ProtonVPN US-NJ#120", "uuid": "u-p", "type": "wireguard", "state": "activated"},
        ]
    )
    controller = VpnController(
        config_dir=tmp_path,
        runner=fake,
        ip_getter=lambda: "1.1.1.1",
        poll_seconds=0,
    )
    assert controller.rotate() is False
    assert "Another VPN is active" in (controller.status()["last_error"] or "")
    assert not any(
        args[:2] in (("connection", "up"), ("connection", "down")) for args in fake.calls
    )


def test_rotate_reports_nmcli_failure(tmp_path):
    class Failing(FakeNM):
        def __call__(self, *args):
            self.calls.append(args)
            if args == ("-t", "-f", "NAME,UUID,TYPE,STATE", "connection", "show"):
                return Proc(0, "MusicSaver WG a:u-a:wireguard:disconnected")
            if args[:2] == ("connection", "up"):
                return Proc(1, "", "Error: not authorized")
            return Proc(0)

    controller = VpnController(
        config_dir=tmp_path,
        runner=Failing(),
        ip_getter=lambda: "1.1.1.1",
        poll_seconds=0,
    )
    assert controller.rotate() is False
    assert "not authorized" in (controller.status()["last_error"] or "")


# -- rotation is only a success when the egress IP actually changes ------------


def test_rotate_returns_false_when_egress_ip_does_not_change(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "disconnected"},
            {"name": CONNECTION_PREFIX + "b", "uuid": "u-b", "type": "wireguard", "state": "disconnected"},
        ]
    )
    controller = VpnController(
        config_dir=tmp_path,
        runner=fake,
        ip_getter=lambda: "1.1.1.1",  # same IP before and after the switch
        poll_seconds=0,
        poll_attempts=3,
    )

    assert controller.rotate() is False
    assert ("connection", "up", "u-a") in fake.calls
    error = controller.status()["last_error"] or ""
    assert "did not change" in error
    assert "1.1.1.1" in error


def test_rotate_returns_true_when_egress_ip_changes(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "disconnected"},
        ]
    )
    ips = iter(["1.1.1.1", "2.2.2.2"])
    controller = VpnController(
        config_dir=tmp_path,
        runner=fake,
        ip_getter=lambda: next(ips, "2.2.2.2"),
        poll_seconds=0,
        poll_attempts=1,
    )

    assert controller.rotate() is True
    assert controller.status()["last_error"] is None
    assert controller.status()["egress_ip"] == "2.2.2.2"


# -- disconnect(): tear down our tunnels, never a foreign VPN ------------------


def test_disconnect_brings_down_only_own_tunnels(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "activated"},
            {"name": CONNECTION_PREFIX + "b", "uuid": "u-b", "type": "wireguard", "state": "disconnected"},
            {"name": "proton0", "uuid": "u-proton", "type": "wireguard", "state": "activated"},
            {"name": "Wired connection 1", "uuid": "u-eth", "type": "802-3-ethernet", "state": "activated"},
        ]
    )
    controller = VpnController(config_dir=tmp_path, runner=fake, ip_getter=lambda: "1.1.1.1")

    assert controller.disconnect() is True

    down_calls = [args for args in fake.calls if args[:2] == ("connection", "down")]
    # Only the activated MusicSaver WG tunnel; the foreign proton0 and the
    # ethernet connection are never touched.
    assert down_calls == [("connection", "down", "u-a")]
    states = {c["name"]: c["state"] for c in fake.conns}
    assert states[CONNECTION_PREFIX + "a"] == "disconnected"
    assert states["proton0"] == "activated"
    assert states["Wired connection 1"] == "activated"


def test_disconnect_does_nothing_when_own_tunnels_are_down(tmp_path):
    fake = FakeNM(
        [
            {"name": CONNECTION_PREFIX + "a", "uuid": "u-a", "type": "wireguard", "state": "disconnected"},
            {"name": "proton0", "uuid": "u-proton", "type": "wireguard", "state": "activated"},
        ]
    )
    controller = VpnController(config_dir=tmp_path, runner=fake, ip_getter=lambda: "1.1.1.1")

    assert controller.disconnect() is False
    assert not [args for args in fake.calls if args[:2] == ("connection", "down")]


def test_disconnect_reports_failures(tmp_path):
    class Failing(FakeNM):
        def __call__(self, *args):
            self.calls.append(args)
            if args == ("-t", "-f", "NAME,UUID,TYPE,STATE", "connection", "show"):
                return Proc(0, "MusicSaver WG a:u-a:wireguard:activated")
            if args[:2] == ("connection", "down"):
                return Proc(1, "", "Error: not authorized")
            return Proc(0)

    controller = VpnController(
        config_dir=tmp_path, runner=Failing(), ip_getter=lambda: "1.1.1.1"
    )

    assert controller.disconnect() is False
    assert "not authorized" in (controller.status()["last_error"] or "")
