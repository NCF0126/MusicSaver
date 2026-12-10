"""USB flash-drive detection and formatting for the 2011 Acura TSX.

The car expects an MBR-partitioned, FAT32 drive with a *small* allocation unit
(cluster) size, fully re-initialised (not a Windows "quick format" leftover).
Verified target spec:

    partition table : MBR (msdos), one primary partition, type 0x0C (FAT32 LBA)
    filesystem      : FAT32
    cluster size    : 4096 bytes  (512 B .. 32 KB selectable; lower is safer)
    label           : ACURA_TSX (<= 11 chars, uppercase)
    capacity        : <= 32 GB recommended

Formatting is destructive and needs root. We never touch non-USB/removable
disks and refuse any disk that hosts a protected mount ("/" etc.).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

TSX_CLUSTER_BYTES = 4096
TSX_LABEL = "ACURA_TSX"
TSX_MAX_RECOMMENDED_BYTES = 32 * 1024 ** 3
MIN_USB_BYTES = 64 * 1024 ** 2
CLUSTER_OPTIONS = (512, 1024, 2048, 4096, 8192, 16384, 32768)

PROTECTED_MOUNTS = {"/", "/home", "/boot", "/boot/efi", "/usr", "/var", "/opt"}
PROJECT_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = PROJECT_ROOT / "scripts" / "format_usb.sh"
# Root-owned copy installed by scripts/install_permissions.sh (safe sudoers target).
INSTALLED_HELPER = Path("/usr/local/libexec/musicsaver-format-usb")

LSBLK_COLUMNS = (
    "NAME,PATH,SIZE,TYPE,TRAN,RM,HOTPLUG,MODEL,VENDOR,"
    "MOUNTPOINTS,FSTYPE,LABEL,PTTYPE,PARTTYPENAME,UUID,SERIAL"
)


class UsbError(RuntimeError):
    pass


class ElevationRequired(UsbError):
    pass


def _run(cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def helper_path() -> Path:
    """Prefer the root-owned installed helper, else the repo copy."""
    return INSTALLED_HELPER if INSTALLED_HELPER.is_file() else HELPER_PATH


def _no_new_privs() -> bool:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("NoNewPrivs:"):
                return line.split()[1] == "1"
    except OSError:
        pass
    return False


def _sudo_nopasswd(helper: Path) -> bool:
    """True when `sudo -n <helper>` is allowed without a password."""
    if not shutil.which("sudo"):
        return False
    try:
        proc = _run(["sudo", "-n", "-l", str(helper)], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def elevation_capabilities() -> dict:
    """Report how (if at all) this process can elevate to format a drive."""
    if os.geteuid() == 0:
        return {
            "root": True,
            "no_new_privs": _no_new_privs(),
            "pkexec": bool(shutil.which("pkexec")),
            "sudo_nopasswd": False,
            "helper_installed": INSTALLED_HELPER.is_file(),
            "can_format": True,
            "method": "root",
            "setup_command": None,
            "reason": "Running as root.",
        }

    nnp = _no_new_privs()
    helper = helper_path()
    pkexec = bool(shutil.which("pkexec"))
    sudo_np = _sudo_nopasswd(helper)
    can = sudo_np or (pkexec and not nnp)

    if sudo_np:
        method, reason = "sudo", "One-click formatting is enabled (passwordless sudo rule)."
    elif pkexec and not nnp:
        method, reason = "pkexec", "Formatting will ask for your password via the desktop prompt."
    elif nnp:
        method = None
        reason = (
            "This process is sandboxed (no_new_privs), so it cannot elevate. "
            "Start the app from a normal terminal (./run.sh), not from the sandboxed agent shell."
        )
    else:
        method = None
        reason = "No way to elevate. Run the installer once (see setup command)."

    return {
        "root": False,
        "no_new_privs": nnp,
        "pkexec": pkexec,
        "sudo_nopasswd": sudo_np,
        "helper_installed": INSTALLED_HELPER.is_file(),
        "can_format": can,
        "method": method,
        "setup_command": None if sudo_np else f"sudo {PROJECT_ROOT / 'scripts' / 'install_permissions.sh'}",
        "reason": reason,
    }


def _lsblk_json() -> dict:
    if shutil.which("lsblk") is None:
        raise UsbError("lsblk not found; cannot enumerate block devices")
    proc = _run(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS])
    if proc.returncode != 0:
        raise UsbError(f"lsblk failed: {proc.stderr.strip()[:200]}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UsbError("lsblk returned invalid JSON") from exc


_ROOT_SOURCES_CACHE: Optional[set[str]] = None


def _root_sources() -> set[str]:
    """Resolve the source devices of protected mounts (best effort, cached)."""
    global _ROOT_SOURCES_CACHE
    if _ROOT_SOURCES_CACHE is not None:
        return _ROOT_SOURCES_CACHE
    sources: set[str] = set()
    for mount in PROTECTED_MOUNTS:
        try:
            proc = _run(["findmnt", "-no", "SOURCE", mount])
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            src = proc.stdout.strip().split("[")[0].strip()
            if src:
                sources.add(src)
                resolved = os.path.realpath(src)
                sources.add(resolved)
    _ROOT_SOURCES_CACHE = sources
    return sources


def _mounts(part: dict) -> List[str]:
    mp = part.get("mountpoints") or []
    if isinstance(mp, str):
        mp = [mp]
    return [m for m in mp if m]


def _cluster_bytes_for(part: dict) -> Optional[int]:
    """Cluster size of a mounted vfat partition via stat(1); None if unknown."""
    for mp in _mounts(part):
        try:
            proc = _run(["stat", "-f", "-c", "%S", mp])
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
    return None


def _evaluate_tsx(drive: dict) -> Tuple[bool, bool, List[str]]:
    """Return (ready, verified, reasons).

    ready    = structural checks pass (MBR, one FAT32 partition, label ok) and the
               cluster size does not contradict the target;
    verified = ready *and* the cluster size was actually read and equals 4096 B.
    An unmounted drive yields ready=True, verified=False and a reason, so the UI
    can say "cluster unverified" instead of falsely claiming it is ready.
    """
    reasons: List[str] = []
    structural = True
    if drive.get("partition_table") not in ("dos", "msdos"):
        structural = False
        reasons.append("partition table is not MBR (msdos)")
    parts = drive.get("partitions") or []
    if len(parts) != 1:
        structural = False
        reasons.append(f"{len(parts)} partitions (need exactly 1)")
        return False, False, reasons
    part = parts[0]
    if part.get("fstype") not in ("vfat", "fat", "fat32", "msdos"):
        structural = False
        reasons.append("filesystem is not FAT32")
    label = part.get("label") or ""
    if label and len(label) > 11:
        structural = False
        reasons.append("label longer than 11 characters")

    cluster = part.get("cluster_bytes")
    if cluster is None:
        reasons.append("cluster size unverified (drive not mounted) — format to guarantee 4096 B")
    elif cluster != TSX_CLUSTER_BYTES:
        structural = False
        reasons.append(f"cluster size {cluster} B (want {TSX_CLUSTER_BYTES} B)")

    ready = structural
    verified = structural and cluster == TSX_CLUSTER_BYTES
    return ready, verified, reasons


def _drive_from_node(node: dict) -> dict:
    partitions = []
    for child in node.get("children") or []:
        if child.get("type") != "part":
            continue
        partitions.append(
            {
                "device": child.get("path"),
                "name": child.get("name"),
                "size_bytes": int(child.get("size") or 0),
                "fstype": child.get("fstype"),
                "label": child.get("label"),
                "uuid": child.get("uuid"),
                "fsver": child.get("fsver"),
                "mountpoints": _mounts(child),
                "cluster_bytes": _cluster_bytes_for(child),
                "parttypename": child.get("parttypename"),
            }
        )
    drive = {
        "device": node.get("path"),
        "name": node.get("name"),
        "size_bytes": int(node.get("size") or 0),
        "model": (node.get("model") or "").strip() or None,
        "vendor": (node.get("vendor") or "").strip() or None,
        "serial": (node.get("serial") or "").strip() or None,
        "removable": bool(node.get("rm")),
        "hotplug": bool(node.get("hotplug")),
        "transport": node.get("tran"),
        "partition_table": node.get("pttype"),
        "partitions": partitions,
    }
    drive["too_large"] = drive["size_bytes"] > TSX_MAX_RECOMMENDED_BYTES
    ready, verified, reasons = _evaluate_tsx(drive)
    drive["tsx_ready"] = ready
    drive["tsx_verified"] = verified
    drive["tsx_reasons"] = reasons
    return drive


def list_usb_drives() -> List[dict]:
    """Return removable / USB-transport disks (never internal system disks)."""
    data = _lsblk_json()
    protected = _root_sources()
    drives: List[dict] = []
    for node in data.get("blockdevices", []):
        if node.get("type") != "disk":
            continue
        is_usb = node.get("tran") == "usb" or bool(node.get("rm")) or bool(node.get("hotplug"))
        if not is_usb:
            continue
        drive = _drive_from_node(node)
        if not drive["device"] or drive["size_bytes"] <= 0:
            continue
        # Belt-and-braces: never offer a disk that hosts a protected mount.
        protected_hit = any(mp in PROTECTED_MOUNTS for p in drive["partitions"] for mp in p["mountpoints"])
        if protected_hit or drive["device"] in protected or os.path.realpath(drive["device"]) in protected:
            continue
        drives.append(drive)
    return drives


def _sectors_per_cluster(cluster_bytes: int) -> int:
    if cluster_bytes not in CLUSTER_OPTIONS:
        raise UsbError(f"Unsupported cluster size {cluster_bytes}; choose one of {CLUSTER_OPTIONS}")
    return cluster_bytes // 512


def format_commands(device: str, cluster_bytes: int = TSX_CLUSTER_BYTES, label: str = TSX_LABEL,
                    erase: str = "reset") -> List[List[str]]:
    """The exact command sequence used by the root helper (and shown as a dry run)."""
    spc = _sectors_per_cluster(cluster_bytes)
    partition = f"{device}1" if not device[-1].isdigit() else f"{device}p1"
    cmds: List[List[str]] = [
        ["wipefs", "-a", device],
    ]
    if erase == "full":
        cmds.append(["dd", "if=/dev/zero", f"of={device}", "bs=1M", "conv=fsync,notrunc"])
    else:
        # Reset the first 16 MiB so stale MBR/FAT/superblock data cannot survive.
        cmds.append(["dd", "if=/dev/zero", f"of={device}", "bs=1M", "count=16", "conv=fsync,notrunc"])
    cmds += [
        ["parted", "-s", device, "mklabel", "msdos"],
        ["parted", "-s", device, "mkpart", "primary", "fat32", "1MiB", "100%"],
        ["parted", "-s", device, "set", "1", "lba", "on"],
        ["partprobe", device],
        ["mkfs.vfat", "-F", "32", "-s", str(spc), "-n", label, partition],
        ["sync"],
    ]
    return cmds


def _find_drive(device: str) -> Optional[dict]:
    for d in list_usb_drives():
        if d["device"] == device:
            return d
    return None


def assert_safe_to_format(device: str) -> dict:
    if not device or not device.startswith("/dev/"):
        raise UsbError("Device must be an absolute /dev/ path")
    drive = _find_drive(device)
    if drive is None:
        raise UsbError(
            f"{device} is not a currently-detected removable USB disk. "
            "Only USB flash drives can be formatted."
        )
    if drive["size_bytes"] < MIN_USB_BYTES:
        raise UsbError(f"{device} is too small ({drive['size_bytes']} bytes)")
    # Drives above the recommended 32 GB are allowed but flagged by callers
    # (drive['too_large']) so the UI can warn.
    return drive


def _helper_argv(device: str, cluster_bytes: int, label: str, erase: str) -> List[str]:
    return [str(helper_path()), device, str(cluster_bytes), label, erase]


def _run_root(argv: List[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


# --- streaming progress -----------------------------------------------------
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STEP_RE = re.compile(r"^STEP\s+(\d+)\s+(\d+)\s+(.+?)\s*$")
_TOTAL_RE = re.compile(r"^TOTAL\s+(\d+)\s*$")
_VERSION_RE = re.compile(r"^HELPER_VERSION\s+(\d+)\s*$")
_DD_PROGRESS_RE = re.compile(r"^(\d+)\s+bytes\b")


def _resolve_method(
    device: str,
    cluster_bytes: int,
    label: str,
    erase: str,
    method: str,
) -> Tuple[str, List[str], List[str]]:
    """Resolve an elevation method to (method, argv, helper_argv).

    Raises ElevationRequired when nothing can elevate; UsbError for a bad method.
    """
    helper = _helper_argv(device, cluster_bytes, label, erase)
    if method == "auto":
        if os.geteuid() == 0:
            method = "root"
        elif _sudo_nopasswd(helper_path()):
            method = "sudo"
        elif shutil.which("pkexec") and not _no_new_privs():
            method = "pkexec"
        else:
            caps = elevation_capabilities()
            extra = ""
            if caps.get("setup_command"):
                extra = f" One-time setup: {caps['setup_command']}"
            raise ElevationRequired(
                f"Cannot elevate to format. {caps['reason']}{extra} "
                f"Or run manually: sudo {' '.join(helper)}"
            )

    if method == "root":
        if os.geteuid() != 0:
            raise ElevationRequired("method=root requires running as root")
        argv = helper
    elif method == "pkexec":
        argv = ["pkexec", *helper]
    elif method == "sudo":
        argv = ["sudo", "-n", *helper]
    elif method == "sudo-interactive":
        raise ElevationRequired("Run manually: sudo " + " ".join(helper))
    else:
        raise UsbError(f"Unknown method {method}")
    return method, argv, helper


def format_for_tsx(
    device: str,
    cluster_bytes: int = TSX_CLUSTER_BYTES,
    label: str = TSX_LABEL,
    erase: str = "reset",
    method: str = "auto",
    dry_run: bool = False,
) -> dict:
    """Format `device` for the 2011 Acura TSX. Returns a result dict (never raises for
    a *completed* failure; raises UsbError for invalid/safety-rejected requests)."""
    assert_safe_to_format(device)
    _sectors_per_cluster(cluster_bytes)
    label = (label or TSX_LABEL).strip().upper()
    if not label or len(label) > 11 or any(c.isspace() for c in label):
        raise UsbError("FAT label must be 1-11 non-space characters")
    if erase not in ("reset", "full"):
        raise UsbError("erase must be 'reset' or 'full'")

    commands = format_commands(device, cluster_bytes, label, erase)
    plan = {
        "device": device,
        "cluster_bytes": cluster_bytes,
        "label": label,
        "erase": erase,
        "partition_table": "msdos",
        "filesystem": "FAT32",
        "helper": str(helper_path()),
        "commands": commands,
    }

    if dry_run:
        return {"ok": True, "dry_run": True, "method": "dry-run", "plan": plan}

    method, argv, helper = _resolve_method(device, cluster_bytes, label, erase, method)
    proc = _run_root(argv)

    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "method": method,
        "plan": plan,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-4000:],
        "manual_command": "sudo " + " ".join(helper),
    }


def format_streamed(
    device: str,
    cluster_bytes: int = TSX_CLUSTER_BYTES,
    label: str = TSX_LABEL,
    erase: str = "reset",
    method: str = "auto",
    dry_run: bool = False,
):
    """Yield progress events while formatting; the last event has type 'done'.

    Event shapes:
        {"type": "start", "device", "method", "plan"}
        {"type": "version", "version"}
        {"type": "total", "bytes"}
        {"type": "step", "index", "total", "label"}
        {"type": "progress", "done", "total"}
        {"type": "log", "line"}
        {"type": "hint", "message"}
        {"type": "done", "ok", "method", "returncode", "stdout", "plan",
         "manual_command"}

    Invalid or unsafe requests raise UsbError/ElevationRequired before yielding.
    """
    assert_safe_to_format(device)
    _sectors_per_cluster(cluster_bytes)
    label = (label or TSX_LABEL).strip().upper()
    if not label or len(label) > 11 or any(c.isspace() for c in label):
        raise UsbError("FAT label must be 1-11 non-space characters")
    if erase not in ("reset", "full"):
        raise UsbError("erase must be 'reset' or 'full'")

    plan = {
        "device": device,
        "cluster_bytes": cluster_bytes,
        "label": label,
        "erase": erase,
        "partition_table": "msdos",
        "filesystem": "FAT32",
        "helper": str(helper_path()),
        "commands": format_commands(device, cluster_bytes, label, erase),
    }
    if dry_run:
        yield {"type": "done", "ok": True, "dry_run": True, "method": "dry-run", "plan": plan}
        return

    method, argv, helper = _resolve_method(device, cluster_bytes, label, erase, method)
    yield {"type": "start", "device": device, "method": method, "plan": plan}

    total = 0
    seen_version = False
    lines: List[str] = []
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = _ANSI_RE.sub("", raw).strip()
            if not line:
                continue
            lines.append(line)

            m = _VERSION_RE.match(line)
            if m:
                seen_version = True
                yield {"type": "version", "version": int(m.group(1))}
                continue
            m = _STEP_RE.match(line)
            if m:
                yield {
                    "type": "step",
                    "index": int(m.group(1)),
                    "total": int(m.group(2)),
                    "label": m.group(3),
                }
                continue
            m = _TOTAL_RE.match(line)
            if m:
                total = int(m.group(1))
                yield {"type": "total", "bytes": total}
                continue
            m = _DD_PROGRESS_RE.match(line)
            if m and total:
                yield {"type": "progress", "done": int(m.group(1)), "total": total}
                continue

            if not seen_version:
                # Older installed helper: infer coarse stages from its known lines.
                low = line.lower()
                if line.startswith("Formatting "):
                    yield {"type": "step", "index": 1, "total": 6, "label": "Preparing"}
                    continue
                if "zeroing the entire device" in low:
                    yield {"type": "step", "index": 3, "total": 6, "label": "Zeroing the drive"}
                    continue
                if "--- verification ---" in low:
                    yield {"type": "step", "index": 6, "total": 6, "label": "Verifying the result"}
                    continue
            yield {"type": "log", "line": line}
    finally:
        proc.stdout.close()
    rc = proc.wait()

    if not seen_version:
        yield {
            "type": "hint",
            "message": (
                "Installed helper is older than the app. Run "
                "`sudo ./scripts/install_permissions.sh` once for step-by-step progress."
            ),
        }
    yield {
        "type": "done",
        "ok": rc == 0,
        "method": method,
        "returncode": rc,
        "stdout": "\n".join(lines[-120:])[-4000:],
        "plan": plan,
        "manual_command": "sudo " + " ".join(helper),
    }


# --- locating a mounted USB target -----------------------------------------
def mounted_usb_root(device: Optional[str] = None) -> Optional[str]:
    """Return the first mounted partition mountpoint of a USB drive (never mounts)."""
    for drive in list_usb_drives():
        if device and drive["device"] != device:
            continue
        for part in drive.get("partitions") or []:
            for mp in part.get("mountpoints") or []:
                return mp
    return None


def _is_writable(path: str) -> bool:
    """True when a write succeeds in `path` (catches stale read-only mounts)."""
    probe = Path(path) / ".musicsaver-write-probe"
    try:
        probe.write_text("")
    except OSError:
        return False
    try:
        probe.unlink()
    except OSError:
        pass
    return True


def _udisks_mount(drive: dict) -> Optional[str]:
    """Mount the first partition of `drive` read-write and return the mountpoint."""
    if shutil.which("udisksctl") is None:
        return None
    for part in drive.get("partitions") or []:
        existing = mounted_usb_root(drive["device"])
        if existing and not _is_writable(existing):
            # A stale read-only mount (e.g. after an unclean unplug) must be
            # dropped before udisks will hand back a writable one.
            _run(["udisksctl", "unmount", "-b", part["device"]], timeout=30)
        proc = _run(["udisksctl", "mount", "-b", part["device"], "-o", "rw"], timeout=30)
        if proc.returncode == 0:
            return mounted_usb_root(drive["device"])
    return None


def resolve_usb_root(device: Optional[str] = None, auto_mount: bool = False) -> Optional[str]:
    """A writable mountpoint for the target USB.

    Without `auto_mount` this only reports an already-mounted drive. With it,
    udisks is asked to mount the first partition read-write (used after
    formatting, by the explicit "transfer output to USB" action, and at job
    start so a plugged-in-but-unmounted stick does not silently skip copies).
    """
    root = mounted_usb_root(device)
    if not auto_mount:
        return root
    if root and _is_writable(root):
        return root
    for drive in list_usb_drives():
        if device and drive["device"] != device:
            continue
        root = _udisks_mount(drive)
        if root and _is_writable(root):
            return root
    return root  # best effort: report it even if the remount failed
