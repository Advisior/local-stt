"""Dictation stage log, stall watchdog and visible discards (#85 AC-1 to AC-6)."""

import re
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from claude_stt.config import Config
from claude_stt.dictation_log import DictationLog
from claude_stt.errors import RepetitiveOutputError
from claude_stt.hotkey_events import HotkeyEventQueue

_SECRET = "Geheimer Diktattext"
_STAGE = re.compile(r"Dictation stage=(\w+) id=(\w+) ")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _daemon(**config):
    from claude_stt.daemon_service import STTDaemon

    config.setdefault("sound_effects", False)
    d = STTDaemon(Config(**config))
    d._recorder = mock.Mock()
    d._recorder.start.return_value = True
    d._overlay_send = mock.Mock()
    d._engine = mock.Mock()
    return d


class DictationLogTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.log = DictationLog(clock=self.clock)

    def test_ac1_given_a_dictation_when_each_stage_is_marked_then_one_line_with_id_and_duration(self):
        """AC-1: given a dictation, when stages are marked, then one line per stage with id and dur_ms."""
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            did = self.log.begin()
            self.clock.now += 0.05
            self.log.mark(did, "capture_started")
            self.clock.now += 3.0
            self.log.mark(did, "hotkey_stop")
            self.log.end(did, "inserted")
        self.assertRegex(did, r"^[0-9a-f]{8}$")
        self.assertEqual(
            [line.split(":", 2)[2] for line in logs.output],
            [
                f"Dictation stage=hotkey_start id={did} dur_ms=0",
                f"Dictation stage=capture_started id={did} dur_ms=50",
                f"Dictation stage=hotkey_stop id={did} dur_ms=3000",
                f"Dictation stage=end id={did} outcome=inserted total_ms=3050",
            ],
        )

    def test_ac1_given_an_unknown_or_ended_id_when_marked_then_nothing_is_logged(self):
        """AC-1: given no open dictation, when marked or ended, then no line and no error."""
        did = self.log.begin()
        self.log.end(did, "cancelled")
        with self.assertNoLogs("claude_stt.dictation_log"):
            self.log.mark(did, "hotkey_stop")
            self.log.mark(None, "hotkey_stop")
            self.log.end(did, "cancelled")
            self.log.end(None, "cancelled")

    def test_ac2_given_a_stage_over_its_threshold_when_checked_then_one_stall_line(self):
        """AC-2: given transcription running 31 s, when the watchdog checks twice, then one stall line."""
        did = self.log.begin()
        self.log.mark(did, "transcribe_start")
        self.clock.now += 29
        with self.assertNoLogs("claude_stt.dictation_log", "WARNING"):
            self.log.check_stalls()
        self.clock.now += 2
        with self.assertLogs("claude_stt.dictation_log", "WARNING") as logs:
            self.log.check_stalls()
            self.log.check_stalls()
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"stall stage=transcription id={did} running_ms=31000", logs.output[0])

    def test_ac2_given_capture_stop_and_output_thresholds_when_exceeded_then_stall_named(self):
        """AC-2: given capture stop over 2 s and output over 5 s, when checked, then each stage is named."""
        first = self.log.begin()
        self.log.mark(first, "hotkey_stop")
        second = self.log.begin()
        self.log.mark(second, "transcribe_end")
        self.clock.now += 2.1
        with self.assertLogs("claude_stt.dictation_log", "WARNING") as logs:
            self.log.check_stalls()
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"stall stage=capture_stop id={first}", logs.output[0])
        self.clock.now += 3
        with self.assertLogs("claude_stt.dictation_log", "WARNING") as logs:
            self.log.check_stalls()
        self.assertIn(f"stall stage=output id={second}", logs.output[0])

    def test_ac2_given_a_recording_for_minutes_when_checked_then_no_stall(self):
        """AC-2: given a long recording, when checked, then no stall (no threshold for the user's speech)."""
        did = self.log.begin()
        self.log.mark(did, "capture_started")
        self.clock.now += 300
        with self.assertNoLogs("claude_stt.dictation_log", "WARNING"):
            self.log.check_stalls()


class DaemonStageTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("claude_stt.daemon_service.get_active_window", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ac1_given_a_full_dictation_when_it_runs_then_all_stages_logged_without_text(self):
        """AC-1: given press, release, transcription and output, then every stage once, same id, no text."""
        from claude_stt import daemon_service
        from claude_stt.keyboard import InsertResult

        d = _daemon()
        d._recorder.stop.return_value = np.full(32000, 0.1, dtype=np.float32)
        d._engine.transcribe.return_value = _SECRET
        inserted = InsertResult(text=_SECRET + " ", mode="clipboard_paste")
        with self.assertLogs("claude_stt", "INFO") as logs, \
                mock.patch.object(daemon_service, "output_text", return_value=inserted), \
                mock.patch.object(d, "_append_history"):
            d._on_recording_start()
            d._record_start_time -= 2.0
            d._on_recording_stop()
            d._process_transcription(d._transcribe_queue.get_nowait())
        stages = [_STAGE.search(line).groups() for line in logs.output if _STAGE.search(line)]
        self.assertEqual(
            [name for name, _ in stages],
            ["hotkey_start", "capture_started", "hotkey_stop", "capture_stopped",
             "transcribe_start", "transcribe_end", "output_done", "end"],
        )
        self.assertEqual(len({did for _, did in stages}), 1)
        self.assertTrue(any("stage=end" in line and "outcome=inserted" in line for line in logs.output))
        self.assertNotIn("Geheim", "\n".join(logs.output))

    def test_ac1_given_esc_while_recording_when_cancelled_then_end_line_with_outcome(self):
        """AC-1: given a recording, when Esc cancels it, then the dictation ends with outcome=cancelled."""
        d = _daemon()
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._on_recording_start()
            d._on_recording_cancel()
        self.assertIn("outcome=cancelled", logs.output[-1])

    def test_ac2_given_the_daemon_runs_when_watchdog_ticks_then_it_checks_stalls(self):
        """AC-2: given the watchdog thread, when it ticks, then it checks dictations and the hotkey worker."""
        d = _daemon()
        d._dictation_log = mock.Mock()
        d._hotkey = mock.Mock()
        d._hotkey.busy.return_value = None
        d._start_stall_watchdog(interval=0.01)
        time.sleep(0.05)
        d._stop_event.set()
        d._stall_thread.join(timeout=1)
        self.assertTrue(d._dictation_log.check_stalls.called)
        self.assertTrue(d._hotkey.busy.called)


class VisibleDiscardTests(unittest.TestCase):
    def test_ac3_given_a_mic_wakeup_artifact_when_processed_then_discarded_with_hint_no_restart(self):
        """AC-3: given short quiet audio, when processed, then no auto restart and the overlay says why."""
        d = _daemon()
        audio = np.full(12800, 0.0002, dtype=np.float32)  # 0.8 s at about -74 dB
        with mock.patch("claude_stt.daemon_service.threading.Timer") as timer, \
                self.assertLogs("claude_stt", "INFO") as logs:
            d._process_transcription((audio, None))
        timer.assert_not_called()
        d._engine.transcribe.assert_not_called()
        d._overlay_send.assert_called_once_with("HINT Discarded: mic was waking up. Try again.")
        text = "\n".join(logs.output)
        self.assertIn("Mic wakeup artifact", text)
        self.assertNotIn("auto-restarting", text)

    def test_ac3_given_a_wakeup_with_an_id_when_processed_then_end_outcome_mic_wakeup(self):
        """AC-3: given a tracked dictation, when the wakeup discards it, then outcome=mic_wakeup."""
        d = _daemon()
        did = d._dictation_log.begin()
        audio = np.full(12800, 0.0002, dtype=np.float32)
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._process_transcription((audio, None, did))
        self.assertIn(f"stage=end id={did} outcome=mic_wakeup", logs.output[-1])

    def test_ac4_given_repetitive_engine_output_when_processed_then_overlay_shows_discard(self):
        """AC-4: given the engine discards repetitive output, then the overlay says so, nothing inserted."""
        from claude_stt import daemon_service

        d = _daemon()
        d._engine.transcribe.side_effect = RepetitiveOutputError()
        audio = np.full(32000, 0.1, dtype=np.float32)
        with mock.patch.object(daemon_service, "output_text") as output, \
                mock.patch.object(d, "_append_history") as history:
            d._process_transcription((audio, None))
        output.assert_not_called()
        history.assert_not_called()
        d._overlay_send.assert_called_once_with("HINT Discarded: repeated words. Try again.")

    def test_ac4_given_mlx_returns_a_repetition_loop_when_transcribing_then_raises(self):
        """AC-4: given MLX Whisper output with a repetition loop, when transcribing, then RepetitiveOutputError."""
        from claude_stt.engines import mlx_engine

        engine = mlx_engine.MLXWhisperEngine.__new__(mlx_engine.MLXWhisperEngine)
        engine._logger = mock.Mock()
        engine._hf_repo = "repo"
        engine.language = None
        engine.initial_prompt = None
        engine.load_model = lambda: True
        fake = mock.Mock()
        fake.transcribe.return_value = {"text": "Pol Pol Pol Pol Pol Pol"}
        with mock.patch.object(mlx_engine, "_mlx_whisper", fake, create=True):
            with self.assertRaises(RepetitiveOutputError):
                engine.transcribe(np.zeros(16000, dtype=np.float32))


class HotkeyQueueTests(unittest.TestCase):
    def _blocked_queue(self):
        events = HotkeyEventQueue(max_pending=2)
        release = threading.Event()
        entered = threading.Event()

        def block():
            entered.set()
            release.wait(2)

        events.put("start", block)
        self.assertTrue(entered.wait(1))
        self.addCleanup(events.stop)
        self.addCleanup(release.set)
        return events, release

    def test_ac5_given_a_full_queue_when_a_stop_arrives_then_it_is_kept_and_runs(self):
        """AC-5: given a blocked worker and a full queue, when stop arrives, then it is never dropped."""
        events, release = self._blocked_queue()
        ran = []
        events.put("stop", lambda: ran.append("stop1"))
        events.put("start", lambda: ran.append("start"))
        with self.assertLogs("claude_stt.hotkey_events", "WARNING") as logs:
            events.put("start", lambda: ran.append("dropped"))
            events.put("stop", lambda: ran.append("stop2"))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Dropping hotkey event 'start'", logs.output[0])
        release.set()
        deadline = time.monotonic() + 2
        while len(ran) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(ran, ["stop1", "start", "stop2"])

    def test_ac5_given_a_blocked_callback_when_asked_then_busy_reports_label_and_time(self):
        """AC-5: given a callback that blocks, when busy() is asked, then it names the event and its age."""
        events, release = self._blocked_queue()
        label, seconds = events.busy()
        self.assertEqual(label, "start")
        self.assertGreaterEqual(seconds, 0)
        release.set()
        deadline = time.monotonic() + 2
        while events.busy() is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(events.busy())

    def test_ac5_given_the_hotkey_worker_blocked_over_2s_when_checked_then_stall_line(self):
        """AC-5: given the hotkey worker busy 2.5 s, when the watchdog checks, then an AC-2 stall line."""
        log = DictationLog(clock=FakeClock())
        did = log.begin()
        with self.assertLogs("claude_stt.dictation_log", "WARNING") as logs:
            log.check_worker("hotkey_worker", ("stop", 2.5), did)
            log.check_worker("hotkey_worker", ("stop", 3.0), did)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"stall stage=hotkey_worker id={did} running_ms=2500", logs.output[0])
        with self.assertNoLogs("claude_stt.dictation_log", "WARNING"):
            log.check_worker("hotkey_worker", ("stop", 1.0), did)
            log.check_worker("hotkey_worker", None, did)


class OutputModeTests(unittest.TestCase):
    def test_ac6_given_clipboard_paste_when_validated_then_kept_without_warning(self):
        """AC-6: given output_mode clipboard_paste, when validated, then it is kept and nothing is logged."""
        with self.assertNoLogs("claude_stt.config", "WARNING"):
            config = Config(output_mode="clipboard_paste").validate()
        self.assertEqual(config.output_mode, "clipboard_paste")

    def test_ac6_given_the_app_default_output_mode_when_validated_then_accepted(self):
        """AC-6: given the value the menu bar app writes by default, when validated, then accepted."""
        swift = (Path(__file__).resolve().parents[1] / "menubar-app" / "Sources" / "ConfigManager.swift").read_text()
        default = re.search(r'var outputMode: String = "(\w+)"', swift).group(1)
        with self.assertNoLogs("claude_stt.config", "WARNING"):
            config = Config(output_mode=default).validate()
        self.assertEqual(config.output_mode, default)


if __name__ == "__main__":
    unittest.main()
