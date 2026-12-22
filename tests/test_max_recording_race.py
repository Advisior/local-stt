"""First push-to-talk press after idle stopped by the max time check (#90)."""

import threading
import time
import unittest
from unittest import mock

import numpy as np

from claude_stt.config import Config


def _daemon(**config):
    from claude_stt.daemon_service import STTDaemon

    d = STTDaemon(Config(**config))
    d._recorder = mock.Mock()
    d._recorder.start.return_value = True
    d._overlay_send = mock.Mock()
    d._engine = mock.Mock()
    d._hotkey = None
    return d


class MaxRecordingRaceTests(unittest.TestCase):
    def _start_with_check_during_sound(self, d):
        """Start a recording; the main loop's max time check runs while the start sound plays."""
        checks = []

        def slow_sound(name):
            if name == "start":
                t = threading.Thread(target=d._check_max_recording_time)
                t.start()
                checks.append(t)
                t.join(0.3)  # buggy code: the check reaches the lock and waits

        with mock.patch("claude_stt.daemon_service.play_sound", side_effect=slow_sound), \
                mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
            d._on_recording_start()
        for t in checks:
            t.join(2)
        return checks

    def test_given_stale_start_time_when_check_runs_during_start_then_recording_continues(self):
        """Given the previous start 400 s ago, when the max time check runs while the start
        sound plays, then the new recording is not stopped."""
        d = _daemon(sound_effects=True, mute_on_record=False, max_recording_seconds=300)
        d._record_start_time = time.time() - 400

        self.assertEqual(len(self._start_with_check_during_sound(d)), 1)

        self.assertTrue(d._recording)
        d._recorder.stop.assert_not_called()

    def test_given_stale_start_time_when_start_mutes_then_recording_continues(self):
        """Given the previous start 400 s ago, when the check runs during the mute step,
        then the new recording is not stopped."""
        d = _daemon(sound_effects=False, mute_on_record=True, max_recording_seconds=300)
        d._record_start_time = time.time() - 400
        checks = []

        def slow_mute():
            t = threading.Thread(target=d._check_max_recording_time)
            t.start()
            checks.append(t)
            t.join(0.3)

        d._mute_system_audio = slow_mute
        d._restore_system_audio = mock.Mock()
        with mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
            d._on_recording_start()
        for t in checks:
            t.join(2)

        self.assertTrue(d._recording)
        d._recorder.stop.assert_not_called()

    def test_given_a_recording_past_max_time_then_it_stops_and_logs_the_reason(self):
        """Given a recording older than max_recording_seconds, when checked, then it stops
        with reason max_time in the log."""
        d = _daemon(sound_effects=False, mute_on_record=False, max_recording_seconds=300)
        d._recorder.stop.return_value = np.zeros(16000, dtype=np.float32)
        with mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
            d._on_recording_start()
        d._record_start_time = time.time() - 301
        with self.assertLogs("claude_stt.daemon_service", "INFO") as logs:
            d._check_max_recording_time()

        self.assertFalse(d._recording)
        d._recorder.stop.assert_called_once()
        self.assertTrue(any("reason=max_time" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
