"""Critic round 4 on PR #87: engine privacy, visible reasons, transcribe_end (#85)."""

import logging
import queue
import unittest
from unittest import mock

import numpy as np

from claude_stt.config import Config
from claude_stt.hotkey_events import HotkeyEventQueue

_CANARY = "Kanarienvogel Diktat 4711"


def _daemon(**config):
    from claude_stt.daemon_service import STTDaemon

    config.setdefault("sound_effects", False)
    d = STTDaemon(Config(**config))
    d._recorder = mock.Mock()
    d._recorder.start.return_value = True
    d._overlay_send = mock.Mock()
    d._engine = mock.Mock()
    d._hotkey = None
    return d


def _start(d):
    with mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
        d._on_recording_start()


class EnginePrivacyTests(unittest.TestCase):
    def _assert_type_only(self, logger_name, run):
        with self.assertLogs(logger_name, "DEBUG") as logs:
            self.assertEqual(run(), "")
        text = "\n".join(logs.output)
        self.assertNotIn("Kanarienvogel", text)
        self.assertIn("RuntimeError", text)

    def test_privacy_given_whisper_raises_with_transcript_text_when_logged_then_no_message(self):
        """#47 AC-13 kept: given a faster-whisper error carrying text, when logged, then only the type."""
        from claude_stt.engines.whisper import WhisperEngine

        engine = WhisperEngine.__new__(WhisperEngine)
        engine._logger = logging.getLogger("claude_stt.engines.whisper")
        engine.language = None
        engine.initial_prompt = None
        engine.load_model = lambda: True
        engine._model = mock.Mock()
        engine._model.transcribe.side_effect = RuntimeError(f"failed near '{_CANARY}'")
        self._assert_type_only(engine._logger.name, lambda: engine.transcribe(np.zeros(16000, dtype=np.float32)))

    def test_privacy_given_moonshine_raises_with_transcript_text_when_logged_then_no_message(self):
        """#47 AC-13 kept: given a Moonshine error carrying text, when logged, then only the type."""
        from claude_stt.engines import moonshine

        engine = moonshine.MoonshineEngine.__new__(moonshine.MoonshineEngine)
        engine._logger = logging.getLogger("claude_stt.engines.moonshine")
        engine.load_model = lambda: True
        engine._model = mock.Mock()
        failing = mock.Mock(side_effect=RuntimeError(f"failed near '{_CANARY}'"))
        with mock.patch.object(moonshine, "_transcribe_fn", failing):
            self._assert_type_only(engine._logger.name, lambda: engine.transcribe(np.zeros(16000, dtype=np.float32)))

    def test_privacy_given_a_hotkey_callback_raises_with_text_when_logged_then_no_message(self):
        """#47 AC-13 kept: given an undo callback error carrying text, when logged, then only the type."""
        events = HotkeyEventQueue()
        done = mock.Mock()

        def failing():
            done()
            raise RuntimeError(f"undo failed near '{_CANARY}'")

        with self.assertLogs("claude_stt.hotkey_events", "ERROR") as logs:
            events.put("undo", failing)
            events.put("after", lambda: None)
            events.stop()
        text = "\n".join(logs.output)
        self.assertNotIn("Kanarienvogel", text)
        self.assertIn("RuntimeError", text)


class VisibleReasonTests(unittest.TestCase):
    def test_ac3_given_the_transcription_queue_is_full_when_the_key_is_released_then_the_overlay_says_why(self):
        """Expected Behavior: given a full transcription queue, when the recording stops, then a reason is shown."""
        d = _daemon()
        _start(d)
        d._record_start_time -= 2.0
        d._recorder.stop.return_value = np.full(32000, 0.1, dtype=np.float32)
        d._transcribe_queue = queue.Queue(maxsize=1)
        d._transcribe_queue.put_nowait(None)
        d._on_recording_stop()
        self.assertEqual(d._overlay_send.call_args.args[0], "HINT Discarded: still busy with the last dictation.")

    def test_ac3_given_no_audio_was_captured_when_the_key_is_released_then_the_overlay_says_why(self):
        """Expected Behavior: given empty audio, when the recording stops, then a reason is shown."""
        d = _daemon()
        _start(d)
        d._record_start_time -= 2.0
        d._recorder.stop.return_value = np.zeros(0, dtype=np.float32)
        d._on_recording_stop()
        self.assertEqual(d._overlay_send.call_args.args[0], "HINT No audio recorded. Check the microphone.")

    def test_ac3_given_the_engine_raises_when_transcribing_then_the_overlay_says_why(self):
        """Expected Behavior: given an engine error, when transcribing, then a reason is shown."""
        d = _daemon()
        d._engine.transcribe.side_effect = RuntimeError("boom")
        d._process_transcription((np.full(32000, 0.1, dtype=np.float32), None))
        d._overlay_send.assert_called_once_with("HINT Transcription failed. Try again.")


class TranscribeEndTests(unittest.TestCase):
    def test_ac1_given_the_engine_raises_when_transcribing_then_transcribe_end_precedes_end(self):
        """AC-1: given an engine exception, when the dictation ends, then transcribe_end is logged first."""
        d = _daemon()
        did = d._dictation_log.begin()
        d._engine.transcribe.side_effect = RuntimeError("boom")
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._process_transcription((np.full(32000, 0.1, dtype=np.float32), None, did))
        stages = [line.split("stage=")[1].split()[0] for line in logs.output]
        self.assertEqual(stages[-2:], ["transcribe_end", "end"])
        self.assertIn("outcome=failed", logs.output[-1])


if __name__ == "__main__":
    unittest.main()
