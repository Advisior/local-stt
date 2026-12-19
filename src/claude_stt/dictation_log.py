"""Per-dictation stage log and stall watchdog (#85 AC-1, AC-2).

Every dictation gets a short id at the hotkey press. Each stage logs one line
with the time since the previous stage; the dictation ends with one line that
names its outcome. Lines carry ids, stage names and numbers, never text.

A stage that runs past its threshold logs one ``stall`` line while it still
runs, so a blocked worker shows up in daemon.log with the stage it hangs in.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

_logger = logging.getLogger(__name__)

# Stage just marked -> the stage that runs until the next mark.
RUNNING_AFTER = {
    "hotkey_start": "capture_start",
    "capture_started": "recording",
    "hotkey_stop": "capture_stop",
    "cancel": "capture_stop",
    "stream_lost": "capture_stop",
    "capture_stopped": "queue",
    "transcribe_start": "transcription",
    "transcribe_end": "output",
}

# Seconds before a running stage counts as stalled. Recording and queue wait
# have none: the first is the user speaking, the second waits on another
# dictation's transcription, which reports its own stall.
STALL_THRESHOLDS_S = {
    "capture_start": 2.0,
    "capture_stop": 2.0,
    "transcription": 30.0,
    "output": 5.0,
    "hotkey_worker": 2.0,
}


@dataclass
class _Open:
    began: float
    last_mark: float
    running: Optional[str]
    stall_logged: bool = False


class DictationLog:
    """Thread-safe: hotkey worker, transcription worker and watchdog share it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._open: dict[str, _Open] = {}
        self._worker_stalls: set[str] = set()

    def begin(self, received_at: Optional[float] = None) -> str:
        """Open a dictation and log its first stage.

        ``received_at`` is when the hotkey event arrived (same clock); the
        hotkey_start line then shows how long it waited for the worker.
        """
        dictation_id = uuid.uuid4().hex[:8]
        origin = self._clock() if received_at is None else received_at
        with self._lock:
            self._open[dictation_id] = _Open(began=origin, last_mark=origin, running=None)
        self.mark(dictation_id, "hotkey_start")
        return dictation_id

    def mark(self, dictation_id: Optional[str], stage: str) -> None:
        """Log one stage line; an unknown or ended id is ignored."""
        now = self._clock()
        with self._lock:
            entry = self._open.get(dictation_id) if dictation_id else None
            if entry is None:
                return
            dur_ms = _ms(now - entry.last_mark)
            entry.last_mark = now
            entry.running = RUNNING_AFTER.get(stage)
            entry.stall_logged = False
        _logger.info("Dictation stage=%s id=%s dur_ms=%d", stage, dictation_id, dur_ms)

    def end(self, dictation_id: Optional[str], outcome: str) -> None:
        """Close the dictation with its outcome; an unknown or ended id is ignored."""
        now = self._clock()
        with self._lock:
            entry = self._open.pop(dictation_id, None) if dictation_id else None
        if entry is None:
            return
        _logger.info(
            "Dictation stage=end id=%s outcome=%s total_ms=%d",
            dictation_id, outcome, _ms(now - entry.began),
        )

    def check_stalls(self) -> None:
        """Log one stall line per stage that runs past its threshold."""
        now = self._clock()
        stalled = []
        with self._lock:
            for dictation_id, entry in self._open.items():
                limit = STALL_THRESHOLDS_S.get(entry.running or "")
                if limit is None or entry.stall_logged:
                    continue
                running_s = now - entry.last_mark
                if running_s >= limit:
                    entry.stall_logged = True
                    stalled.append((entry.running, dictation_id, running_s))
        for stage, dictation_id, running_s in stalled:
            _log_stall(stage, dictation_id, running_s)

    def check_worker(
        self, stage: str, busy: Optional[tuple[str, float]], dictation_id: Optional[str]
    ) -> None:
        """Stall line for a worker thread stuck in one callback (#85 AC-5).

        ``busy`` is (event label, seconds in the callback) or None when idle.
        One line per blocked callback; a new block logs again.
        """
        limit = STALL_THRESHOLDS_S[stage]
        if busy is None or busy[1] < limit:
            self._worker_stalls.discard(stage)
            return
        if stage in self._worker_stalls:
            return
        self._worker_stalls.add(stage)
        _log_stall(stage, dictation_id or "-", busy[1])


def _log_stall(stage: str, dictation_id: str, running_s: float) -> None:
    _logger.warning("stall stage=%s id=%s running_ms=%d", stage, dictation_id, _ms(running_s))


def _ms(seconds: float) -> int:
    return round(seconds * 1000)
