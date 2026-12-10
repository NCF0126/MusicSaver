"""Refresh VLC's media library (ml.xspf) after a conversion job.

VLC keeps its media library in ``~/.local/share/vlc/ml.xspf``.  When VLC exits
it rewrites that file from memory, so this module **never writes while VLC is
running** -- doing so would simply be discarded, or worse, race the shutdown
write.  It also refuses when the file is missing, unparseable, or when the user
has disabled the feature with ``MUSICSAVER_VLC_REFRESH=0``.

The update is deliberately minimal: append the ``file://`` URIs that are not
already listed, using the same ``<track>`` shape VLC itself writes, plus the
matching ``<vlc:item tid="..."/>`` entry in the root extension.  A backup of the
old file is written to ``.state/vlc_ml_before_<epoch>.xspf`` first, and the new
file is written atomically (temp file + ``os.replace``).  A second call with the
same paths adds nothing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Optional

from .dedupe import read_duration
from .tagger import read_tags

XSPF_NS = "http://xspf.org/ns/0/"
VLC_NS = "http://www.videolan.org/vlc/playlist/ns/0/"
VLC_APP = "http://www.videolan.org/vlc/playlist/0"

# Keep the same prefixes VLC writes (default namespace + vlc:).
ET.register_namespace("", XSPF_NS)
ET.register_namespace("vlc", VLC_NS)

_DISABLED_VALUES = {"0", "false", "no", "off", "disabled"}


def library_path() -> Path:
    """The XSPF library to update (``MUSICSAVER_VLC_ML`` overrides it)."""
    override = os.environ.get("MUSICSAVER_VLC_ML", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local/share/vlc/ml.xspf"


def state_dir() -> Path:
    """Where the backup is written (``MUSICSAVER_STATE_DIR`` overrides it)."""
    override = os.environ.get("MUSICSAVER_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / ".state"


def _result(updated: bool, added: int, reason: str) -> dict:
    return {"updated": bool(updated), "added": int(added), "reason": reason}


def _disabled() -> bool:
    return os.environ.get("MUSICSAVER_VLC_REFRESH", "1").strip().lower() in _DISABLED_VALUES


def _vlc_running() -> bool:
    """True when a process named exactly ``vlc`` is running."""
    try:
        completed = subprocess.run(
            ["pgrep", "-x", "vlc"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # If pgrep itself is unavailable, fall through: the missing/unparseable
        # file checks above still protect the important cases.
        return False
    return completed.returncode == 0


def _canonical_uri(value: str) -> str:
    """A comparable ``file://`` URI (percent-encoding normalised)."""
    text = (value or "").strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        path = urllib.parse.unquote(text[len("file://") :])
        return "file://" + urllib.parse.quote(path, safe="/")
    return text


def _file_uri(path: Path) -> str:
    absolute = Path(path).expanduser().absolute()
    return "file://" + urllib.parse.quote(absolute.as_posix(), safe="/")


def _next_track_id(root: ET.Element) -> int:
    highest = -1
    for element in root.iter(f"{{{VLC_NS}}}id"):
        try:
            highest = max(highest, int((element.text or "").strip()))
        except (TypeError, ValueError):
            continue
    return highest + 1


def _root_extension(root: ET.Element) -> ET.Element:
    for extension in root.findall(f"{{{XSPF_NS}}}extension"):
        if extension.get("application") == VLC_APP:
            return extension
    return ET.SubElement(root, f"{{{XSPF_NS}}}extension", {"application": VLC_APP})


def _backup(path: Path) -> Optional[Path]:
    try:
        target_dir = state_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"vlc_ml_before_{int(time.time())}.xspf"
        shutil.copy2(path, target)
        return target
    except OSError:
        return None


def _atomic_write(tree: ET.ElementTree, path: Path) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        if hasattr(ET, "indent"):
            ET.indent(tree, space="\t")
        with tmp.open("wb") as handle:
            tree.write(handle, encoding="UTF-8", xml_declaration=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def refresh(added_paths: list[str]) -> dict:
    """Append the job's newly written files to VLC's media library.

    Returns ``{"updated": bool, "added": n, "reason": str}``.  It never raises:
    a VLC problem must not turn a successful conversion into a failed job.
    """
    if _disabled():
        return _result(False, 0, "VLC refresh disabled by MUSICSAVER_VLC_REFRESH")

    path = library_path()
    if not path.is_file():
        return _result(False, 0, "VLC media library not found")

    if _vlc_running():
        return _result(False, 0, "VLC is running; it rewrites ml.xspf on exit")

    try:
        tree = ET.parse(path)
    except (ET.ParseError, OSError) as exc:
        return _result(False, 0, f"could not parse VLC media library: {type(exc).__name__}")

    root = tree.getroot()
    track_list = root.find(f"{{{XSPF_NS}}}trackList")
    if track_list is None:
        return _result(False, 0, "not an XSPF media library (no trackList)")

    existing = {
        _canonical_uri(element.text or "")
        for element in root.iter(f"{{{XSPF_NS}}}location")
    }
    existing.discard("")

    next_id = _next_track_id(root)
    new_ids: List[int] = []
    for raw in added_paths or []:
        text = str(raw or "").strip()
        if not text:
            continue
        candidate = Path(text).expanduser()
        if not candidate.is_file():
            continue
        uri = _file_uri(candidate)
        if uri in existing:
            continue

        tags = read_tags(candidate)
        track = ET.SubElement(track_list, f"{{{XSPF_NS}}}track")
        ET.SubElement(track, f"{{{XSPF_NS}}}location").text = uri
        title = (tags.get("title") or "").strip() or candidate.stem
        ET.SubElement(track, f"{{{XSPF_NS}}}title").text = title
        creator = (tags.get("artist") or "").strip()
        if creator:
            ET.SubElement(track, f"{{{XSPF_NS}}}creator").text = creator
        album = (tags.get("album") or "").strip()
        if album:
            ET.SubElement(track, f"{{{XSPF_NS}}}album").text = album
        duration = read_duration(candidate)
        if duration is not None:
            ET.SubElement(track, f"{{{XSPF_NS}}}duration").text = str(
                int(round(duration * 1000))
            )
        extension = ET.SubElement(
            track, f"{{{XSPF_NS}}}extension", {"application": VLC_APP}
        )
        ET.SubElement(extension, f"{{{VLC_NS}}}id").text = str(next_id)

        existing.add(uri)
        new_ids.append(next_id)
        next_id += 1

    if not new_ids:
        return _result(False, 0, "no new tracks to add")

    root_extension = _root_extension(root)
    for track_id in new_ids:
        ET.SubElement(root_extension, f"{{{VLC_NS}}}item", {"tid": str(track_id)})

    if _backup(path) is None:
        return _result(False, 0, "could not back up VLC media library")

    try:
        _atomic_write(tree, path)
    except Exception as exc:  # noqa: BLE001 - VLC must never fail a job
        return _result(False, 0, f"could not write VLC media library: {type(exc).__name__}")

    return _result(True, len(new_ids), f"added {len(new_ids)} track(s) to VLC")
