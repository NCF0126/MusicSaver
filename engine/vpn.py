"""Rotate the download egress IP using NetworkManager WireGuard connections.

The Proton VPN Linux app integrates with NetworkManager, which already manages
WireGuard tunnels **and DNS** natively. So the clean approach on this machine is:

1. import Proton ``.conf`` exports as NetworkManager connections (``nmcli
   connection import``), and
2. switch between those connections (``nmcli connection up``).

This needs no root helper, no sudoers rule, and no ``resolvconf`` -- a major
advantage on Parrot OS, where ``resolvconf`` conflicts with NetworkManager's DNS
management. The active NetworkManager connection supplies the tunnel DNS.

``nmcli`` refuses WireGuard configs whose filename is not a valid (<=15 byte)
interface name, so each config is copied to a short ``msvpnXXXXXX.conf`` temp
file for import; the resulting connection is then renamed to a readable id.

Everything degrades to "not available" when ``nmcli`` or the configs are
missing, so downloads keep working without a VPN.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "musicsaver" / "wireguard"
CONNECTION_PREFIX = "MusicSaver WG "
IFACE_PREFIX = "msvpn"

_IP_ENDPOINTS = ("https://api.ipify.org", "https://ifconfig.me/ip")
_NM_TIMEOUT = 90


class _Result:
    """A subprocess.CompletedProcess lookalike for internal failure paths."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def egress_ip(timeout: float = 8.0) -> Optional[str]:
    """Return the current public egress IP, or None when it cannot be read."""
    for url in _IP_ENDPOINTS:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoints
                ip = resp.read().decode("utf-8", "replace").strip()
            if ip:
                return ip
        except Exception:  # noqa: BLE001 - status must never raise
            continue
    return None


def find_configs(config_dir: str | Path | None = None) -> List[Path]:
    """Return the WireGuard ``.conf`` files available for import."""
    directory = Path(config_dir or os.environ.get("MUSICSAVER_VPN_DIR") or DEFAULT_CONFIG_DIR).expanduser()
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.conf") if p.is_file() and not p.name.startswith("."))


def _slug(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_.@" else "-" for ch in name).strip("-")
    return (cleaned or "config")[:40]


def _short_iface(path: Path) -> str:
    """A valid <=15 byte interface name derived from the source file."""
    try:
        digest = hashlib.sha1(path.name.encode() + path.read_bytes()).hexdigest()[:6]
    except OSError:
        digest = hashlib.sha1(path.name.encode()).hexdigest()[:6]
    return f"{IFACE_PREFIX}{digest}"


class VpnController:
    """Switch between imported NetworkManager WireGuard connections."""

    def __init__(
        self,
        config_dir: str | Path | None = None,
        runner=None,
        ip_getter=None,
        poll_seconds: float = 1.0,
        poll_attempts: int = 8,
    ) -> None:
        self.config_dir = Path(
            config_dir or os.environ.get("MUSICSAVER_VPN_DIR") or DEFAULT_CONFIG_DIR
        ).expanduser()
        self._runner = runner or self._run_nmcli
        self._ip_getter = ip_getter or egress_ip
        self._poll_seconds = poll_seconds
        self._poll_attempts = poll_attempts

        self._index = -1
        self._last_rotation: Optional[float] = None
        self._last_ip: Optional[str] = None
        self._last_error: Optional[str] = None

    # -- nmcli ------------------------------------------------------------

    def _run_nmcli(self, *args):
        try:
            return subprocess.run(
                ["nmcli", *args],
                capture_output=True,
                text=True,
                timeout=_NM_TIMEOUT,
                check=False,
            )
        except FileNotFoundError:
            return _Result(127, "", "nmcli not found (is NetworkManager installed?)")
        except Exception as exc:  # noqa: BLE001
            return _Result(1, "", f"{type(exc).__name__}: {exc}")

    def _connections(self) -> List[dict]:
        proc = self._runner("-t", "-f", "NAME,UUID,TYPE,STATE", "connection", "show")
        if getattr(proc, "returncode", 1) != 0:
            return []
        rows: List[dict] = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split(":")
            if len(parts) < 4:
                continue
            rows.append(
                {"name": parts[0], "uuid": parts[1], "type": parts[2], "state": parts[3]}
            )
        return rows

    def wireguard_connections(self) -> List[dict]:
        return [
            c
            for c in self._connections()
            if c["type"] == "wireguard" and c["name"].startswith(CONNECTION_PREFIX)
        ]

    # -- capability -------------------------------------------------------

    @property
    def available(self) -> bool:
        return bool(self.wireguard_connections())

    def status(self) -> dict:
        conns = self.wireguard_connections()
        active = next((c for c in conns if c["state"] == "activated"), None)
        return {
            "backend": "networkmanager",
            "available": bool(conns),
            "connections": [c["name"] for c in conns],
            "config_count": len(conns),
            "config_dir": str(self.config_dir),
            "current_config": active["name"] if active else None,
            "egress_ip": self._ip_getter() if conns else None,
            "last_rotation": self._last_rotation,
            "last_error": self._last_error,
        }

    # -- import -----------------------------------------------------------

    def import_configs(self, source_dir: str | Path | None = None) -> dict:
        """Import every ``.conf`` in a directory as a NetworkManager connection."""
        directory = Path(source_dir or self.config_dir).expanduser()
        configs = find_configs(directory)
        if not configs:
            return {
                "imported": 0,
                "skipped": 0,
                "errors": [f"no .conf files found in {directory}"],
                "connections": [c["name"] for c in self.wireguard_connections()],
            }

        existing = {c["name"] for c in self.wireguard_connections()}
        seen_hashes: set = set()
        imported = 0
        skipped = 0
        errors: List[str] = []

        for path in configs:
            conn_id = CONNECTION_PREFIX + _slug(path.stem)
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                digest = None
            # Duplicate configs (same file content) point at the same server and
            # would not rotate the IP — import the first and skip the rest.
            if digest and digest in seen_hashes:
                skipped += 1
                continue
            if conn_id in existing:
                skipped += 1
                continue
            if digest:
                seen_hashes.add(digest)

            iface = _short_iface(path)
            tmpdir = tempfile.mkdtemp(prefix="musicsaver-wg-")
            tmp_conf = Path(tmpdir) / f"{iface}.conf"
            try:
                shutil.copyfile(path, tmp_conf)
                tmp_conf.chmod(0o600)
                proc = self._runner(
                    "connection", "import", "type", "wireguard", "file", str(tmp_conf)
                )
                if getattr(proc, "returncode", 1) != 0:
                    errors.append(f"{path.name}: {(getattr(proc, 'stderr', '') or '').strip()}")
                    continue
                # Never auto-activate: a full-tunnel WireGuard connection with
                # autoconnect=yes would grab the default route on wifi reconnect /
                # boot and block WAN when the tunnel is down.
                mod = self._runner(
                    "connection", "modify", iface,
                    "connection.id", conn_id,
                    "connection.autoconnect", "no",
                )
                if getattr(mod, "returncode", 1) != 0:
                    errors.append(
                        f"{path.name}: rename failed: {(getattr(mod, 'stderr', '') or '').strip()}"
                    )
                    # The import succeeded under the short interface name; count it.
                    existing.add(iface)
                    imported += 1
                    continue
                existing.add(conn_id)
                imported += 1
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

        return {
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
            "connections": [c["name"] for c in self.wireguard_connections()],
        }

    # -- rotation ---------------------------------------------------------

    def rotate(self) -> bool:
        """Bring the next imported connection up, then retire the previous one.

        Never touches non-MusicSaver WireGuard connections (the Proton VPN app's
        ``proton0``, for example): taking those down while the Proton kill switch
        is active blackholes the whole machine. If such a connection is active,
        rotation is refused and the caller is told to disconnect it first.
        """
        conns = self.wireguard_connections()
        if not conns:
            self._last_error = "No imported WireGuard connections; import Proton .conf files first."
            return False

        foreign = [
            c
            for c in self._connections()
            if c["type"] == "wireguard"
            and c["state"] == "activated"
            and not c["name"].startswith(CONNECTION_PREFIX)
        ]
        if foreign:
            names = ", ".join(c["name"] for c in foreign)
            self._last_error = (
                f"Another VPN is active ({names}). Disconnect it and turn off its "
                "kill switch before rotating."
            )
            return False

        before = self._ip_getter()
        self._index = (self._index + 1) % len(conns)
        target = conns[self._index]

        # Bring the new tunnel up first so there is never a no-tunnel window.
        proc = self._runner("connection", "up", target["uuid"])
        if getattr(proc, "returncode", 1) != 0:
            self._last_error = (
                getattr(proc, "stderr", "") or "nmcli connection up failed"
            ).strip()
            return False

        # Then retire the previous MusicSaver connection (leave foreign VPNs alone).
        for conn in conns:
            if conn["uuid"] != target["uuid"] and conn["state"] == "activated":
                self._runner("connection", "down", conn["uuid"])

        self._last_rotation = time.time()
        self._last_error = None

        for _ in range(self._poll_attempts):
            if self._poll_seconds:
                time.sleep(self._poll_seconds)
            ip = self._ip_getter()
            if ip and ip != before:
                self._last_ip = ip
                return True
        self._last_ip = self._ip_getter()
        # The tunnel switched but the egress IP did not: the rotation is not
        # effective (usually two configs for the same server), so report it
        # honestly instead of pretending the block was worked around.
        same = f" (still {self._last_ip})" if self._last_ip else ""
        self._last_error = (
            f"Egress IP did not change after switching to {target['name']}{same}. "
            "Import configs for different servers so rotation changes the exit IP."
        )
        return False

    def disconnect(self) -> bool:
        """Bring down the app's own WireGuard tunnels (return to normal egress).

        Only ``MusicSaver WG ...`` connections are touched: a foreign VPN (the
        ProtonVPN app's ``proton0``, for example) is never disturbed, because
        taking it down under an active kill switch would blackhole the machine.
        Returns True when at least one tunnel was actually brought down.
        """
        down = 0
        errors: List[str] = []
        for conn in self.wireguard_connections():
            if conn["state"] != "activated":
                continue
            proc = self._runner("connection", "down", conn["uuid"])
            if getattr(proc, "returncode", 1) != 0:
                detail = (getattr(proc, "stderr", "") or "").strip() or "nmcli connection down failed"
                errors.append(f"{conn['name']}: {detail}")
                continue
            down += 1
        if errors:
            self._last_error = "Could not disconnect " + "; ".join(errors)
        elif down:
            self._last_error = None
            self._last_ip = None
        return down > 0
