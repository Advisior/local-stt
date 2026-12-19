"""Critic round 3 on PR #87: privacy, cancel delivery, ids, log path, output stall (#85)."""

import io
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import numpy as np

from claude_stt.config import Config
from claude_stt.dictation_log import DictationLog
from claude_stt.hotkey import _PYNPUT_AVAILABLE, HotkeyListener
from claude_stt.hotkey_events import HotkeyEventQueue

from tests.test_stt_report import stt_report

if _PYNPUT_AVAILABLE:
    from pynput import keyboard

_CANARY = "Kanarienvogel Diktat 4711"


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


class EnginePrivacyTests(unittest.TestCase):
    def _assert_no_canary(self, engine, module, backend_attr, call):
        backend = mock.Mock()
        call(backend).side_effect = RuntimeError(f"decoder failed near '{_CANARY}'")
        with mock.patch.object(module, backend_attr, backend, create=True), \
                self.assertLogs(engine._logger.name, "DEBUG") as logs:
            self.assertEqual(engine.transcribe(np.zeros(16000, dtype=np.float32)), "")
        text = "\n".join(logs.output)
        self.assertNotIn("Kanarienvogel", text)
        self.assertIn("RuntimeError", text)

    def test_privacy_given_mlx_raises_with_transcript_text_when_logged_then_no_message(self):
        """#47 AC-13 kept: given an MLX error carrying text, when logged, then only the type."""
        import logging

        from claude_stt.engines import mlx_engine

        engine = mlx_engine.MLXWhisperEngine.__new__(mlx_engine.MLXWhisperEngine)
        engine._logger = logging.getLogger("claude_stt.engines.mlx_engine")
        engine._hf_repo = "repo"
        engine.language = None
        engine.initial_prompt = None
        engine.load_model = lambda: True
        self._assert_no_canary(engine, mlx_engine, "_mlx_whisper", lambda b: b.transcribe)

    def test_privacy_given_parakeet_raises_with_transcript_text_when_logged_then_no_message(self):
        """#47 AC-13 kept: given a Parakeet error carrying text, when logged, then only the type."""
        import logging

        from claude_stt.engines import parakeet_engine

        engine = parakeet_engine.ParakeetEngine.__new__(parakeet_engine.ParakeetEngine)
        engine._logger = logging.getLogger("claude_stt.engines.parakeet_engine")
        engine._model = mock.Mock()
        engine._model.preprocessor_config.sample_rate = 16000
        engine._model.generate.side_effect = RuntimeError(f"decoder failed near '{_CANARY}'")
        engine.load_model = lambda: True
        with mock.patch.object(parakeet_engine, "mx", mock.Mock(), create=True), \
                mock.patch.object(parakeet_engine, "get_logmel", mock.Mock(), create=True), \
                self.assertLogs(engine._logger.name, "DEBUG") as logs:
            self.assertEqual(engine.transcribe(np.zeros(16000, dtype=np.float32)), "")
        text = "\n".join(logs.output)
        self.assertNotIn("Kanarienvogel", text)
        self.assertIn("RuntimeError", text)


@unittest.skipUnless(_PYNPUT_AVAILABLE, "pynput unavailable in this environment")
class CancelDeliveryTests(unittest.TestCase):
    def test_ac5_given_a_full_queue_when_esc_then_release_in_push_to_talk_then_cancel_still_runs(self):
        """AC-5: given a blocked worker and full queue, when Esc and release, then the cancel callback runs."""
        release = threading.Event()
        events = []
        listener = HotkeyListener(
            hotkey="ctrl+shift+space",
            mode="push-to-talk",
            on_start=lambda: (events.append("start"), release.wait(2)),
            on_stop=lambda: events.append("stop"),
            on_cancel=lambda: events.append("cancel"),
        )
        listener._events = HotkeyEventQueue(max_pending=1)
        self.addCleanup(listener.stop)
        hotkey = (keyboard.Key.ctrl, keyboard.Key.shift, keyboard.Key.space)
        for key in hotkey:
            listener._handle_press(key)
        time.sleep(0.1)  # the worker is inside on_start now
        listener._events.put("filler", lambda: None)
        listener.cancel_armed = True
        listener._handle_press(keyboard.Key.esc)
        for key in (keyboard.Key.esc, *reversed(hotkey)):
            listener._handle_release(key)
        release.set()
        deadline = time.monotonic() + 2
        while "cancel" not in events and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(events, ["start", "cancel"])


class CancelIdTests(unittest.TestCase):
    def test_ac1_given_a_new_dictation_starts_during_cancel_when_it_ends_then_only_the_old_id_is_cancelled(self):
        """AC-1: given another dictation begins while cancel stops the recorder, then outcome=cancelled names the old id."""
        d = _daemon()
        _start(d)
        old_id = d._dictation_id

        def parallel_start():
            d._dictation_id = d._dictation_log.begin()

        d._recorder.stop.side_effect = parallel_start
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._on_recording_cancel()
        ends = [line for line in logs.output if "stage=end" in line]
        self.assertEqual(len(ends), 1)
        self.assertIn(f"id={old_id} outcome=cancelled", ends[0])


class ReportDefaultLogTests(unittest.TestCase):
    def test_ac7_given_no_log_flag_when_config_dir_is_overridden_then_the_report_reads_its_daemon_log(self):
        """AC-7: given LOCAL_STT_CONFIG_DIR, when --log is omitted, then daemon.log there is read."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "daemon.log").write_text(
                "2026-12-21 10:00:00,000 INFO claude_stt.daemon_service: Recording started\n",
                encoding="utf-8",
            )
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"LOCAL_STT_CONFIG_DIR": tmp}), redirect_stdout(out):
                self.assertEqual(stt_report.main(["--since", "2026-12-21", "--until", "2026-12-21"]), 0)
        self.assertIn("recordings started 1", out.getvalue())


class OutputStageTests(unittest.TestCase):
    def test_ac2_given_history_write_blocks_when_the_watchdog_checks_then_stall_stage_output(self):
        """AC-2: given _append_history() blocks 6 s after output, when checked, then stall stage=output."""
        from claude_stt import daemon_service
        from claude_stt.keyboard import InsertResult

        clock = FakeClock()
        d = _daemon(clock=clock)
        did = d._dictation_log.begin()
        d._engine.transcribe.return_value = "Hallo Welt"

        def slow_history(*_args):
            clock.now += 6.0
            d._dictation_log.check_stalls()

        inserted = InsertResult(text="Hallo Welt ", mode="clipboard_paste")
        with mock.patch.object(daemon_service, "output_text", return_value=inserted), \
                mock.patch.object(d, "_append_history", side_effect=slow_history), \
                self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._process_transcription((np.full(32000, 0.1, dtype=np.float32), None, did))
        self.assertTrue(any(f"stall stage=output id={did}" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
