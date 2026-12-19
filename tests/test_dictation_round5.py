"""Critic round 5 on PR #87: stage gaps and queue pairing (#85 AC-1, AC-7)."""

import unittest
from datetime import date
from unittest import mock

import numpy as np

from claude_stt.config import Config

from tests.test_stt_report import stt_report

_DS = "INFO claude_stt.daemon_service"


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


def _stages(logs):
    return [line.split("stage=")[1].split()[0] for line in logs.output if "stage=" in line]


class StageGapTests(unittest.TestCase):
    def _process(self, seconds):
        d = _daemon()
        did = d._dictation_log.begin()
        audio = np.full(int(16000 * seconds), 0.0002, dtype=np.float32)
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            d._process_transcription((audio, None, did))
        return _stages(logs)

    def test_ac1_given_a_mic_wakeup_when_discarded_then_transcribe_end_precedes_end(self):
        """AC-1: given a wakeup artifact, when discarded after transcribe_start, then transcribe_end before end."""
        self.assertEqual(self._process(0.8)[-2:], ["transcribe_end", "end"])

    def test_ac1_given_too_quiet_audio_when_discarded_then_transcribe_end_precedes_end(self):
        """AC-1: given too quiet audio, when discarded after transcribe_start, then transcribe_end before end."""
        self.assertEqual(self._process(3.0)[-2:], ["transcribe_end", "end"])

    def test_ac1_given_esc_when_the_recorder_stopped_then_capture_stopped_precedes_end(self):
        """AC-1: given Esc, when the recorder has stopped, then capture_stopped before end."""
        d = _daemon()
        with self.assertLogs("claude_stt.dictation_log", "INFO") as logs:
            with mock.patch("claude_stt.daemon_service.get_active_window", return_value=None):
                d._on_recording_start()
            d._on_recording_cancel()
        self.assertEqual(_stages(logs)[-3:], ["cancel", "capture_stopped", "end"])


_DROP_LOG = f"""\
2026-12-22 10:00:00,000 {_DS}: Recording started
2026-12-22 10:00:03,000 {_DS}: Recording stopped (3.0s)
2026-12-22 10:00:03,001 WARNING claude_stt.daemon_service: Dropping transcription; queue is full
2026-12-22 10:00:10,000 {_DS}: Recording started
2026-12-22 10:00:13,000 {_DS}: Recording stopped (3.0s)
2026-12-22 10:00:13,100 {_DS}: Transcribing audio (48000 samples, -30.0 dB)...
2026-12-22 10:00:14,100 {_DS}: Transcribed 5 words
"""


class QueuePairingTests(unittest.TestCase):
    def test_ac7_given_a_dropped_recording_when_the_next_one_is_picked_up_then_queue_latency_pairs_with_it(self):
        """AC-7: given a queue-full drop, when a later dictation is picked up, then its queue wait is 100 ms."""
        stats = stt_report.analyse(_DROP_LOG.splitlines(), date(2026, 12, 22), date(2026, 12, 22))
        self.assertEqual(stats.derived["queue"], [100])


if __name__ == "__main__":
    unittest.main()
