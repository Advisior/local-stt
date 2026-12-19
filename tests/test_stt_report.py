"""Tests for scripts/stt-report.py (#85 AC-7). Synthetic log lines only."""

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "stt-report.py"
_spec = importlib.util.spec_from_file_location("stt_report", _SCRIPT)
stt_report = importlib.util.module_from_spec(_spec)
sys.modules["stt_report"] = stt_report  # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(stt_report)

_DS = "INFO claude_stt.daemon_service"
_LEGACY_LOG = f"""\
2026-12-11 09:00:00,000 {_DS}: Recording started
2026-12-12 10:00:00,000 {_DS}: Recording started
2026-12-12 10:00:03,000 {_DS}: Recording stopped (3.0s)
2026-12-12 10:00:03,200 {_DS}: Transcribing audio (48000 samples, -30.0 dB)...
2026-12-12 10:00:04,200 {_DS}: Transcribed 7 words
2026-12-12 10:05:00,000 {_DS}: Recording started
2026-12-12 10:05:00,800 {_DS}: Recording stopped (0.8s)
2026-12-12 10:05:00,900 {_DS}: Mic wakeup artifact (0.8s, -60.0 dB) — auto-restarting recording
2026-12-12 10:05:01,000 {_DS}: Recording started
2026-12-12 10:05:04,000 {_DS}: Recording stopped (3.0s)
2026-12-12 10:05:04,400 {_DS}: Transcribing audio (48000 samples, -30.0 dB)...
2026-12-12 10:05:07,400 {_DS}: Transcribed 9 words
2026-12-13 11:00:00,000 {_DS}: Recording started
2026-12-13 11:00:00,100 {_DS}: Skipping: recording too short (0.1s < 0.3s threshold) — auto-restarting
2026-12-13 11:00:00,400 {_DS}: Recording started
2026-12-13 11:00:02,000 {_DS}: Recording stopped (1.6s)
2026-12-13 11:00:02,100 {_DS}: Transcribing audio (25600 samples, -30.0 dB)...
2026-12-13 11:00:03,100 WARNING claude_stt.engines.mlx_engine: Repetitive output detected (likely CPU load), discarding transcription
2026-12-13 11:00:03,100 {_DS}: No speech detected
2026-12-13 11:01:00,000 WARNING claude_stt.hotkey: Dropping hotkey event 'stop'; queue full
2026-12-13 11:01:00,000 WARNING claude_stt.hotkey: Dropping hotkey event 'start'; queue full
2026-12-13 11:01:01,000 WARNING claude_stt.daemon_service: Dropping transcription; queue is full
2026-12-13 11:02:00,000 {_DS}: Unrelated message with secret dictation words
2026-12-19 08:00:00,000 {_DS}: Recording started
"""

_STAGE_LOG = f"""\
2026-12-20 10:00:00,000 {_DS}: Dictation stage=hotkey_start id=aa11 dur_ms=0
2026-12-20 10:00:00,050 {_DS}: Dictation stage=capture_started id=aa11 dur_ms=50
2026-12-20 10:00:03,050 {_DS}: Dictation stage=hotkey_stop id=aa11 dur_ms=3000
2026-12-20 10:00:03,150 {_DS}: Dictation stage=capture_stopped id=aa11 dur_ms=100
2026-12-20 10:00:03,200 {_DS}: Dictation stage=transcribe_start id=aa11 dur_ms=50
2026-12-20 10:00:04,200 {_DS}: Dictation stage=transcribe_end id=aa11 dur_ms=1000
2026-12-20 10:00:04,400 {_DS}: Dictation stage=output_done id=aa11 dur_ms=200
2026-12-20 10:00:04,400 {_DS}: Dictation stage=end id=aa11 outcome=inserted total_ms=4400
2026-12-20 10:01:00,000 {_DS}: Dictation stage=hotkey_start id=bb22 dur_ms=0
2026-12-20 10:01:00,050 {_DS}: Dictation stage=capture_started id=bb22 dur_ms=50
2026-12-20 10:01:02,000 {_DS}: Dictation stage=hotkey_stop id=bb22 dur_ms=1950
2026-12-20 10:01:04,000 WARNING claude_stt.dictation_log: stall stage=capture_stop id=bb22 running_ms=2000
2026-12-20 10:02:00,000 {_DS}: Dictation stage=hotkey_start id=cc33 dur_ms=0
2026-12-20 10:02:00,500 {_DS}: Dictation stage=end id=cc33 outcome=mic_wakeup total_ms=500
"""


def _run(text: str, since: str, until: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "daemon.log"
        log.write_text(text, encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = stt_report.main(["--since", since, "--until", until, "--log", str(log)])
        assert code == 0
        return out.getvalue()


class ReportTests(unittest.TestCase):
    def test_ac7_given_legacy_lines_when_reporting_a_range_then_counts_restarts_discards_drops(self):
        """AC-7: given pre-fix log lines, when reporting 12.12. to 18.12., then counts per event type."""
        stats = stt_report.analyse(
            _LEGACY_LOG.splitlines(), date(2026, 12, 12), date(2026, 12, 18)
        )
        self.assertEqual(stats.counts["recording_started"], 5)
        self.assertEqual(stats.counts["wakeup_restart"], 1)
        self.assertEqual(stats.counts["too_short_restart"], 1)
        self.assertEqual(stats.dictations, 3)  # 5 recordings minus 2 auto restarts
        self.assertEqual(stats.counts["transcribed"], 2)
        self.assertEqual(stats.counts["repetitive_discard"], 1)
        self.assertEqual(stats.counts["hotkey_drop_stop"], 1)
        self.assertEqual(stats.counts["hotkey_drop_start"], 1)
        self.assertEqual(stats.counts["transcription_drop"], 1)
        # silent = 2 restarts + 1 repetitive + 3 drops
        self.assertEqual(stats.silent_events, 6)

    def test_ac7_given_legacy_lines_when_reporting_then_derives_stage_latencies(self):
        """AC-7: given pre-fix lines, when reporting, then queue and transcription p50/p95 come from timestamps."""
        stats = stt_report.analyse(
            _LEGACY_LOG.splitlines(), date(2026, 12, 12), date(2026, 12, 18)
        )
        self.assertEqual(sorted(stats.derived["queue"]), [100, 100, 200, 400])
        self.assertEqual(sorted(stats.derived["transcription"]), [1000, 1000, 3000])
        self.assertEqual(sorted(stats.derived["recording"]), [800, 1600, 3000, 3000])
        self.assertEqual(stt_report.percentile([100, 200, 400], 50), 200)
        self.assertEqual(stt_report.percentile([100, 200, 400], 95), 400)
        self.assertIsNone(stt_report.percentile([], 50))

    def test_ac7_given_stage_lines_when_reporting_then_counts_stalls_and_unfinished_dictations(self):
        """AC-7: given AC-1/AC-2 lines, when reporting, then stage p50, stalls and hangs come from them."""
        stats = stt_report.analyse(
            _STAGE_LOG.splitlines(), date(2026, 12, 20), date(2026, 12, 20)
        )
        self.assertEqual(stats.staged["transcription"], [1000])
        self.assertEqual(stats.staged["output"], [200])
        self.assertEqual(stats.staged["capture_stop"], [100])
        self.assertEqual(stats.stalls, {"capture_stop": 1})
        self.assertEqual(stats.outcomes, {"inserted": 1, "mic_wakeup": 1})
        self.assertEqual(stats.unfinished, 1)  # bb22 never ended

    def test_ac7_given_any_log_when_printing_then_no_message_text_appears(self):
        """AC-7: given a line with free text, when printing the report, then only numbers and event types appear."""
        out = _run(_LEGACY_LOG, "2026-12-12", "2026-12-18")
        self.assertNotIn("secret", out)
        self.assertNotIn("dictation words", out)
        self.assertIn("dictations", out)
        self.assertIn("p95", out)

    def test_ac7_given_an_empty_range_when_printing_then_reports_zero_without_error(self):
        """AC-7: given no lines in range, when printing, then zero counts and no division error."""
        out = _run(_LEGACY_LOG, "2027-01-01", "2027-01-07")
        self.assertIn("dictations: 0", out)

    def test_ac7_given_since_after_until_when_running_then_exits_with_error(self):
        """AC-7: given an inverted range, when running, then exit code 2."""
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(io.StringIO()):
            stt_report.main(["--since", "2026-12-18", "--until", "2026-12-12", "--log", "x"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()


_DL = "WARNING claude_stt.dictation_log"
_AFTER_FIX_LOG = f"""\
2026-12-21 10:00:00,000 {_DS}: Recording started
2026-12-21 10:00:00,000 {_DS}: Dictation stage=hotkey_start id=dd44 dur_ms=0
2026-12-21 10:00:03,000 {_DS}: Recording stopped (3.0s)
2026-12-21 10:00:04,000 WARNING claude_stt.engines.mlx_engine: Repetitive output detected (likely CPU load), discarding transcription
2026-12-21 10:00:04,000 {_DS}: Dictation stage=end id=dd44 outcome=repetitive total_ms=4000
2026-12-21 10:01:00,000 {_DS}: Recording started
2026-12-21 10:01:00,000 {_DS}: Dictation stage=hotkey_start id=ee55 dur_ms=0
2026-12-21 10:01:33,000 {_DL}: stall stage=transcription id=ee55 running_ms=30000
2026-12-21 10:01:34,000 {_DL}: stall stage=output id=ee55 running_ms=5000
2026-12-21 10:01:40,000 {_DS}: Dictation stage=end id=ee55 outcome=inserted total_ms=40000
2026-12-21 10:02:00,000 {_DS}: Recording started
2026-12-21 10:02:00,000 {_DS}: Dictation stage=hotkey_start id=ff66 dur_ms=0
2026-12-21 10:02:05,000 {_DS}: Dictation stage=end id=ff66 outcome=inserted total_ms=5000
2026-12-21 10:03:00,000 {_DL}: stall stage=hotkey_worker id=- running_ms=2000
"""


class HangRateTests(unittest.TestCase):
    def test_ac7_given_stalls_and_a_visible_repetitive_discard_when_reporting_then_hang_rate_counts_stalls_only(self):
        """AC-7: given stage lines, when reporting, then stalled dictations count as hangs, a visible discard does not."""
        stats = stt_report.analyse(
            _AFTER_FIX_LOG.splitlines(), date(2026, 12, 21), date(2026, 12, 21)
        )
        self.assertEqual(stats.dictations, 3)
        self.assertEqual(stats.counts["repetitive_discard"], 1)
        self.assertEqual(stats.stalled_dictations, 2)  # ee55 once, plus the id-less worker stall
        self.assertEqual(stats.hangs, 2)
        self.assertIn("hang rate): 66.7 %", _run(_AFTER_FIX_LOG, "2026-12-21", "2026-12-21"))

    def test_ac7_given_a_legacy_repetitive_discard_when_reporting_then_it_still_counts_as_silent(self):
        """AC-7: given a repetitive discard outside any stage-tracked dictation, then it counts as silent."""
        stats = stt_report.analyse(_LEGACY_LOG.splitlines(), date(2026, 12, 12), date(2026, 12, 18))
        self.assertEqual(stats.counts["repetitive_discard"], 1)
        self.assertEqual(stats.counts["repetitive_silent"], 1)


_ACROSS_SINCE_LOG = f"""\
2026-12-20 23:59:58,000 {_DS}: Dictation stage=hotkey_start id=ab12 dur_ms=0
2026-12-21 00:00:04,000 WARNING claude_stt.engines.mlx_engine: Repetitive output detected (likely CPU load), discarding transcription
2026-12-21 00:00:04,000 {_DS}: Dictation stage=end id=ab12 outcome=repetitive total_ms=6000
"""


class RangeEdgeTests(unittest.TestCase):
    def test_ac7_given_a_dictation_starting_before_since_when_its_repetitive_discard_is_shown_then_not_silent(self):
        """AC-7: given hotkey_start before --since, when the end line says outcome=repetitive, then not silent."""
        stats = stt_report.analyse(
            _ACROSS_SINCE_LOG.splitlines(), date(2026, 12, 21), date(2026, 12, 21)
        )
        self.assertEqual(stats.counts["repetitive_discard"], 1)
        self.assertEqual(stats.counts["repetitive_silent"], 0)
