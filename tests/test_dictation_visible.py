"""Hotkey wait, stop stages and visible discards (#85 AC-1 to AC-3, critic round 1)."""

import threading
import time
import unittest
from unittest import mock

import numpy as np

from claude_stt.config import Config
from claude_stt.dictation_log import DictationLog
from claude_stt.hotkey_events import HotkeyEventQueue


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _daemon(clock=None, **config):
    from claude_stt.daemon_service import STTDaemon

    config.setdefault("sound_effects", False)
    d = STTDaemon(Config(**config))
    d._recorder = mock.Mock()
    d._recorder.start.return_value = True
    d._overlay_send = mock.Mock()
    d._engine = mock.Mock()
    d._hotkey = None
    if clock is not None:
        d._dictation_log = DictationLog(clock=clock)
    return d


def _start(d):
    with mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
        d._on_recording_start()


class HotkeyWaitTests(unittest.TestCase):
    def test_ac1_given_an_event_queued_behind_a_blocked_callback_when_it_runs_then_received_at_is_the_put_time(self):
        """AC-1: given a start queued behind a blocked callback, when it runs, then received_at() is its enqueue time."""
        events = HotkeyEventQueue()
        release = threading.Event()
        seen = []
        events.put("stop", release.wait)
        put_at = time.monotonic()
        events.put("start", lambda: seen.append((events.received_at(), time.monotonic())))
        time.sleep(0.2)
        release.set()
        deadline = time.monotonic() + 2
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
        events.stop()
        received, ran = seen[0]
        self.assertAlmostEqual(received, put_at, delta=0.05)
        self.assertGreaterEqual(ran - received, 0.15)
        self.assertIsNone(events.received_at())

    def test_ac1_given_a_received_time_when_the_dictation_begins_then_hotkey_start_logs_the_wait(self):
        """AC-1: given a hotkey received 1.5 s ago, when the dictation begins, then hotkey_start dur_ms=1500."""
        clock = FakeClock()
        log = DictationLog(clock=clock)
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            did = log.begin(received_at=clock.now - 1.5)
            log.end(did, "cancelled")
        self.assertTrue(logs.output[0].endswith(f"stage=hotkey_start id={did} dur_ms=1500"))
        self.assertIn("total_ms=1500", logs.output[1])

    def test_ac1_given_the_hotkey_waited_in_the_queue_when_recording_starts_then_the_wait_is_logged(self):
        """AC-1: given the start event waited 1.2 s, when the daemon starts recording, then hotkey_start carries it."""
        clock = FakeClock()
        d = _daemon(clock=clock)
        d._hotkey = mock.Mock()
        d._hotkey.received_at.return_value = clock.now - 1.2
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            _start(d)
        self.assertIn("stage=hotkey_start", logs.output[0])
        self.assertTrue(logs.output[0].endswith("dur_ms=1200"))


class StopStageTests(unittest.TestCase):
    def _assert_capture_stop_stall(self, d, clock, act):
        def slow_stop():
            clock.now += 3.0
            d._dictation_log.check_stalls()
            return np.zeros(0, dtype=np.float32)

        d._recorder.stop.side_effect = slow_stop
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            act()
        self.assertTrue(any("stall stage=capture_stop" in line for line in logs.output), logs.output)

    def test_ac2_given_the_stream_died_when_recovery_stops_the_recorder_then_capture_stop_has_a_stall_limit(self):
        """AC-2: given a dead stream, when recovery calls recorder.stop() for 3 s, then stall stage=capture_stop."""
        clock = FakeClock()
        d = _daemon(clock=clock)
        _start(d)
        d._recorder.ensure_alive.return_value = False
        d._recorder.device_name.return_value = "mic"
        self._assert_capture_stop_stall(d, clock, d._check_audio_stream)

    def test_ac2_given_esc_when_cancel_stops_the_recorder_then_capture_stop_has_a_stall_limit(self):
        """AC-2: given Esc, when recorder.stop() hangs 3 s, then stall stage=capture_stop."""
        clock = FakeClock()
        d = _daemon(clock=clock)
        _start(d)
        self._assert_capture_stop_stall(d, clock, d._on_recording_cancel)


class VisibleReasonTests(unittest.TestCase):
    def test_ac3_given_a_too_short_recording_when_it_stops_then_no_restart_and_the_overlay_says_why(self):
        """AC-3: given a too short recording, when it stops, then recorder stopped, no restart, reason shown."""
        d = _daemon(min_recording_seconds=1.0)
        _start(d)
        did = d._dictation_id
        d._overlay_send.reset_mock()
        with mock.patch("claude_stt.daemon_service.threading.Timer") as timer, \
                self.assertLogs("claude_stt", "INFO") as logs:
            d._on_recording_stop()
        timer.assert_not_called()
        d._recorder.stop.assert_called_once_with()
        self.assertTrue(d._transcribe_queue.empty())
        d._overlay_send.assert_called_once_with("HINT Discarded: recording too short. Try again.")
        text = "\n".join(logs.output)
        self.assertNotIn("auto-restarting", text)
        self.assertIn(f"stage=end id={did} outcome=too_short", text)

    def test_ac1_given_a_too_short_recording_when_it_stops_then_capture_stopped_before_end(self):
        """AC-1: given a too short recording, when the recorder stops, then capture_stopped precedes the end line."""
        d = _daemon(min_recording_seconds=1.0)
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            _start(d)
            d._on_recording_stop()
        stages = [line.split("stage=")[1].split()[0] for line in logs.output]
        self.assertEqual(stages[-2:], ["capture_stopped", "end"])

    def test_ac3_given_too_quiet_audio_when_processed_then_the_overlay_says_why(self):
        """AC-3: given long audio below min_audio_db, when processed, then the overlay names the reason."""
        d = _daemon()
        audio = np.full(48000, 0.0002, dtype=np.float32)  # 3 s at about -74 dB
        d._process_transcription((audio, None))
        d._engine.transcribe.assert_not_called()
        d._overlay_send.assert_called_once_with("HINT Discarded: too quiet. Check the microphone.")

    def test_ac3_given_no_speech_in_the_transcript_when_processed_then_the_overlay_says_why(self):
        """AC-3: given the engine returns no text, when processed, then the overlay names the reason."""
        d = _daemon()
        d._engine.transcribe.return_value = "  "
        d._process_transcription((np.full(32000, 0.1, dtype=np.float32), None))
        d._overlay_send.assert_called_once_with("HINT No speech detected. Try again.")


if __name__ == "__main__":
    unittest.main()
