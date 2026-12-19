"""Hotkey event queue and its worker thread (#85 AC-5).

Hotkey callbacks run one after another on a worker thread, so the listener
thread never blocks. A full queue drops new events, except ``stop`` and
``cancel``: either one dropped leaves a recording running with nobody holding
the key, which looks like a hang. ``busy()`` tells a watchdog how long the current callback
has been running, so a blocked worker can be logged as a stall. Each event
keeps the time it arrived: ``received_at()`` gives it to the running callback,
so time spent queued behind a blocked callback is not lost (#85 AC-1).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
from typing import Callable, Optional

MAX_PENDING = 8
# A dropped stop or cancel leaves the recording running after the listener
# already cleared its recording flag.
NEVER_DROPPED = frozenset({"stop", "cancel"})

_logger = logging.getLogger(__name__)

_Item = Optional[tuple[str, Optional[Callable[[], None]], float]]


class HotkeyEventQueue:
    def __init__(self, max_pending: int = MAX_PENDING):
        self._max_pending = max_pending
        # Unbounded: the limit is applied in put() so a stop can pass it.
        self._queue: "queue.Queue[_Item]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._busy: Optional[tuple[str, float, float]] = None  # label, started, received

    def ensure_running(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="claude-stt-hotkey-worker", daemon=True
        )
        self._thread.start()

    def put(self, label: str, callback: Optional[Callable[[], None]]) -> None:
        self.ensure_running()
        if label not in NEVER_DROPPED and self._queue.qsize() >= self._max_pending:
            _logger.warning("Dropping hotkey event '%s'; queue full", label)
            return
        self._queue.put_nowait((label, callback, time.monotonic()))

    def busy(self) -> Optional[tuple[str, float]]:
        """(label, seconds) of the callback running now, or None when idle."""
        current = self._busy
        if current is None:
            return None
        label, since, _received = current
        return label, time.monotonic() - since

    def received_at(self) -> Optional[float]:
        """time.monotonic() at which the running callback's event was queued."""
        current = self._busy
        return current[2] if current else None

    def stop(self) -> None:
        self._stop.set()
        self._queue.put_nowait(None)
        if self._thread:
            self._thread.join(timeout=1.0)
            if self._thread.is_alive():
                _logger.warning("Hotkey worker did not exit cleanly")
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                return
            label, callback, received = item
            if not callback:
                continue
            self._busy = (label, time.monotonic(), received)
            try:
                callback()
            except Exception as exc:
                # Type and frames only: an undo error can carry inserted text (#47 AC-13).
                frames = "".join(traceback.format_tb(exc.__traceback__))
                _logger.error("Hotkey callback failed: %s (%s)\n%s", label, type(exc).__name__, frames)
            finally:
                self._busy = None
