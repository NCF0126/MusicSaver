"""Background watcher that broadcasts USB insert/remove events to SSE clients."""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Dict, Optional, Set

from engine.usb import list_usb_drives

log = logging.getLogger("musicsaver.usb")

POLL_SECONDS = 2.0


def _state_key(drive: dict) -> tuple:
    parts = tuple(
        (p.get("device"), p.get("fstype"), p.get("label"), tuple(p.get("mountpoints") or []))
        for p in drive.get("partitions") or []
    )
    return (
        drive.get("partition_table"),
        drive.get("tsx_ready"),
        drive.get("tsx_verified"),
        parts,
    )


class UsbWatcher:
    def __init__(self, on_insert: Optional[Callable[[dict], None]] = None) -> None:
        self._subscribers: Set[asyncio.Queue] = set()
        self._known: Dict[str, dict] = {}
        self._task: Optional[asyncio.Task] = None
        self._primed = False
        # Called (off the event loop) when a drive is inserted, so the app can
        # record what the stick holds even if the user never opens the USB tab.
        self.on_insert = on_insert

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def snapshot(self) -> list:
        try:
            return list_usb_drives()
        except Exception as exc:  # noqa: BLE001
            log.warning("USB enumeration failed: %s", exc)
            return []

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    def _publish(self, event: dict) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                drives = await asyncio.to_thread(list_usb_drives)
                current = {d["device"]: d for d in drives}
            except Exception as exc:  # noqa: BLE001
                log.warning("USB poll failed: %s", exc)
                current = {}

            if not self._primed:
                # First poll establishes the baseline; existing drives are shown
                # in the UI but do not trigger an "inserted" prompt.
                self._known = current
                self._primed = True
            else:
                for device, drive in current.items():
                    if device not in self._known:
                        if self.on_insert is not None:
                            try:
                                await asyncio.to_thread(self.on_insert, drive)
                            except Exception as exc:  # noqa: BLE001 - never stop the watcher
                                log.warning("could not record inserted drive: %s", exc)
                        self._publish({"type": "inserted", "drive": drive})
                    elif _state_key(drive) != _state_key(self._known[device]):
                        self._publish({"type": "changed", "drive": drive})
                for device, drive in self._known.items():
                    if device not in current:
                        self._publish({"type": "removed", "device": device, "drive": drive})
                self._known = current

            await asyncio.sleep(POLL_SECONDS)
