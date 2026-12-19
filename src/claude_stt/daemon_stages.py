"""Stall watchdog and visible discards for STTDaemon (#85), kept apart to stay small."""

from __future__ import annotations

import threading
from typing import Optional

from .sounds import play_sound

# Overlay reasons for a dictation that ends without text (AC-3, AC-4).
WAKEUP_HINT = "HINT Discarded: mic was waking up. Try again."
REPETITIVE_HINT = "HINT Discarded: repeated words. Try again."
STALL_CHECK_SECONDS = 0.25


def dictation_id_of(item) -> Optional[str]:
    """Queue items carry the dictation id third; older callers pass two fields."""
    return item[2] if item is not None and len(item) > 2 else None


class DictationStagesMixin:
    """Needs config, _dictation_log, _dictation_id, _hotkey, _stop_event and
    _overlay_send from STTDaemon."""

    _stall_thread: Optional[threading.Thread] = None

    def _start_stall_watchdog(self, interval: float = STALL_CHECK_SECONDS) -> None:
        """AC-2, AC-5: own thread, so a blocked worker or main loop cannot hide a stall."""
        def watch() -> None:
            while not self._stop_event.wait(interval):
                self._dictation_log.check_stalls()
                if self._hotkey:
                    self._dictation_log.check_worker(
                        "hotkey_worker", self._hotkey.busy(), self._dictation_id
                    )

        self._stall_thread = threading.Thread(target=watch, name="claude-stt-stalls", daemon=True)
        self._stall_thread.start()

    def _discard(self, dictation_id: Optional[str], outcome: str, hint: str) -> None:
        """End a dictation without text and show the reason (AC-3, AC-4)."""
        self._overlay_send(hint)
        if self.config.sound_effects:
            play_sound("warning")
        self._dictation_log.end(dictation_id, outcome)
