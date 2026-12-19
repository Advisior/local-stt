#!/usr/bin/env python3
"""Hang rate and per-stage latency from daemon.log for a date range (#85 AC-7).

  stt-report.py --since 2026-12-12 --until 2026-12-18 [--log PATH]

Prints numbers and event type names only, never a log message: every line is
matched against fixed patterns and reduced to its event type, timestamp and
numeric fields. Standard library plus the daemon's config module for the
default log path.

Two sources of stage latency:
  derived  from the log lines every daemon version writes (recording length,
           queue wait from stop to worker pickup, transcription time)
  staged   from the per-dictation stage lines (#85 AC-1), once they exist
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional



def default_log() -> Path:
    """daemon.log in the daemon's config dir, honouring overrides and legacy."""
    try:
        from claude_stt.config import Config
    except ImportError:  # run without the package installed
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from claude_stt.config import Config
    return Config.get_config_dir() / "daemon.log"


_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) [A-Z]+ [\w.]+: (.*)$"
)

# (event type, pattern). First match wins; the message itself is never kept.
_EVENTS: tuple[tuple[str, re.Pattern], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("recording_started", r"^Recording started$"),
        ("recording_stopped", r"^Recording stopped \((\d+(?:\.\d+)?)s\)$"),
        ("transcribing", r"^Transcribing audio \("),
        ("transcribed", r"^Transcribed \d+ words$"),
        ("no_speech", r"^No speech detected$"),
        ("repetitive_discard", r"^Repetitive output detected"),
        ("wakeup_restart", r"^Mic wakeup artifact .*auto-restarting"),
        ("wakeup_discard", r"^Mic wakeup artifact .*discarded"),
        ("too_short_restart", r"^Skipping: recording too short .*auto-restarting"),
        ("too_short", r"^Skipping: recording too short"),
        ("too_quiet", r"^Skipping: audio too quiet"),
        ("hotkey_drop_start", r"^Dropping hotkey event 'start'"),
        ("hotkey_drop_stop", r"^Dropping hotkey event 'stop'"),
        ("hotkey_drop_other", r"^Dropping hotkey event "),
        ("transcription_drop", r"^Dropping transcription; queue is full$"),
        ("output_failed", r"^Failed to output transcription$"),
        ("transcription_failed", r"^Transcription failed"),
        ("no_input", r"^No microphone input from "),
        ("daemon_start", r"^claude-stt daemon starting"),
        ("stage", r"^Dictation stage=(\w+) id=(\w+) (?:dur_ms=(\d+)|outcome=(\w+))"),
        ("stall", r"^stall stage=(\w+) id=([\w-]+)"),
    )
)

# Worker pickup ends the queue wait; these end a transcription.
_PICKUP = {"transcribing", "wakeup_restart", "wakeup_discard", "too_quiet"}
_TRANSCRIPTION_END = {"transcribed", "no_speech", "repetitive_discard", "transcription_failed"}
# A dictation the user sees nothing for.
_DROPS = ("hotkey_drop_start", "hotkey_drop_stop", "hotkey_drop_other", "transcription_drop")
# A repetitive discard was silent until #85 AC-4. Since then the daemon follows
# it with an end line outcome=repetitive and shows the reason in the overlay;
# a discard without that end line counts as repetitive_silent.
_SILENT = ("wakeup_restart", "too_short_restart", "repetitive_silent") + _DROPS
_AUTO_RESTARTS = ("wakeup_restart", "too_short_restart")

# Stage line name -> the interval its dur_ms measures (#85 AC-1).
_STAGE_INTERVAL = {
    "hotkey_start": "hotkey_wait",
    "capture_started": "capture_start",
    "hotkey_stop": "recording",
    "cancel": "recording",
    "stream_lost": "recording",
    "capture_stopped": "capture_stop",
    "transcribe_start": "queue",
    "transcribe_end": "transcription",
    "output_done": "output",
}
_STAGE_ORDER = ("hotkey_wait", "capture_start", "recording", "capture_stop", "queue", "transcription", "output")


@dataclass
class Stats:
    counts: Counter = field(default_factory=Counter)
    per_day: dict = field(default_factory=lambda: defaultdict(Counter))
    derived: dict = field(default_factory=lambda: defaultdict(list))
    staged: dict = field(default_factory=lambda: defaultdict(list))
    stalls: dict = field(default_factory=dict)
    outcomes: dict = field(default_factory=dict)
    unfinished: int = 0
    stalled_dictations: int = 0

    @property
    def dictations(self) -> int:
        """Recordings the user started: auto restarts are not a new dictation."""
        restarts = sum(self.counts[name] for name in _AUTO_RESTARTS)
        return max(self.counts["recording_started"] - restarts, 0)

    @property
    def silent_events(self) -> int:
        return sum(self.counts[name] for name in _SILENT)

    @property
    def hangs(self) -> int:
        """Dictations the user saw nothing for, or that stalled in a stage."""
        return self.silent_events + self.stalled_dictations


def percentile(values: list[int], pct: int) -> Optional[int]:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(pct / 100 * len(ordered)), 1)
    return ordered[rank - 1]


def _classify(message: str) -> tuple[Optional[str], Optional[re.Match]]:
    for name, pattern in _EVENTS:
        match = pattern.search(message)
        if match:
            return name, match
    return None, None


def analyse(lines: Iterable[str], since: date, until: date) -> Stats:
    stats = Stats()
    stops: list[datetime] = []  # FIFO: stopped recordings waiting for the worker
    transcribing_since: Optional[datetime] = None
    stalls: Counter = Counter()
    outcomes: Counter = Counter()
    open_ids: set[str] = set()
    stalled_ids: set[str] = set()
    idless_stalls = 0
    repetitive_pending = 0  # discard lines not yet matched by an end line

    for line in lines:
        parsed = _LINE.match(line)
        if not parsed:
            continue
        stamp = datetime.strptime(parsed.group(1), "%Y-%m-%d %H:%M:%S").replace(
            microsecond=int(parsed.group(2)) * 1000
        )
        if not since <= stamp.date() <= until:
            continue
        event, match = _classify(parsed.group(3))
        if event is None:
            continue
        day = stamp.date().isoformat()

        if event == "stage":
            stage, dictation_id, dur_ms, outcome = match.groups()
            if stage == "hotkey_start":
                open_ids.add(dictation_id)
            elif stage == "end":
                open_ids.discard(dictation_id)
                outcomes[outcome] += 1
                if outcome == "repetitive" and repetitive_pending:
                    repetitive_pending -= 1
            if stage in _STAGE_INTERVAL and dur_ms is not None:
                stats.staged[_STAGE_INTERVAL[stage]].append(int(dur_ms))
            continue
        if event == "stall":
            stalls[match.group(1)] += 1
            stats.per_day[day]["stall"] += 1
            if match.group(2) == "-":
                idless_stalls += 1
            else:
                stalled_ids.add(match.group(2))
            continue
        if event == "repetitive_discard":
            repetitive_pending += 1

        stats.counts[event] += 1
        stats.per_day[day][event] += 1
        if event == "recording_stopped":
            stats.derived["recording"].append(round(float(match.group(1)) * 1000))
            stops.append(stamp)
        elif event in _PICKUP and stops:
            stats.derived["queue"].append(_ms(stamp - stops.pop(0)))
            if event == "transcribing":
                transcribing_since = stamp
        elif event in _TRANSCRIPTION_END and transcribing_since is not None:
            stats.derived["transcription"].append(_ms(stamp - transcribing_since))
            transcribing_since = None
        elif event == "transcription_drop" and stops:
            stops.pop()  # the dropped recording never reaches the worker
        elif event == "daemon_start":
            stops.clear()
            transcribing_since = None

    stats.stalls = dict(stalls)
    stats.outcomes = dict(outcomes)
    stats.unfinished = len(open_ids)
    stats.stalled_dictations = len(stalled_ids) + idless_stalls
    stats.counts["repetitive_silent"] = repetitive_pending
    return stats


def _ms(delta) -> int:
    return round(delta.total_seconds() * 1000)


def _fmt(value: Optional[int]) -> str:
    return "-" if value is None else str(value)


def _latency_rows(title: str, samples: dict) -> list[str]:
    rows = [title, f"  {'stage':<14}{'n':>6}{'p50':>8}{'p95':>8}"]
    for stage in _STAGE_ORDER:
        values = samples.get(stage, [])
        if values:
            rows.append(
                f"  {stage:<14}{len(values):>6}{_fmt(percentile(values, 50)):>8}"
                f"{_fmt(percentile(values, 95)):>8}"
            )
    if len(rows) == 2:
        rows.append("  (no samples)")
    return rows


def render(stats: Stats, since: date, until: date) -> str:
    c = stats.counts
    dictations = stats.dictations
    rate = f"{stats.hangs / dictations * 100:.1f} %" if dictations else "-"
    lines = [
        f"Local-STT report {since.isoformat()} to {until.isoformat()}",
        f"dictations: {dictations} (recordings started {c['recording_started']}, "
        f"daemon starts {c['daemon_start']})",
        f"transcribed: {c['transcribed']}",
        f"silent restarts: mic wakeup {c['wakeup_restart']}, too short {c['too_short_restart']}",
        f"visible discards: mic wakeup {c['wakeup_discard']}, too short {c['too_short']}, "
        f"too quiet {c['too_quiet']}, no speech {c['no_speech']}",
        f"repetitive discards: {c['repetitive_discard']} (silent {c['repetitive_silent']})",
        f"drops: hotkey start {c['hotkey_drop_start']}, hotkey stop {c['hotkey_drop_stop']}, "
        f"other hotkey {c['hotkey_drop_other']}, transcription {c['transcription_drop']}",
        f"failures: output {c['output_failed']}, transcription {c['transcription_failed']}, "
        f"no input {c['no_input']}",
        "stalls: " + (", ".join(f"{k} {v}" for k, v in sorted(stats.stalls.items())) or "0"),
        "outcomes: " + (", ".join(f"{k} {v}" for k, v in sorted(stats.outcomes.items())) or "-"),
        f"dictations without end line: {stats.unfinished}",
        f"stalled dictations: {stats.stalled_dictations}",
        f"silent or stalled per dictation (hang rate): {rate}",
        "",
    ]
    lines += _latency_rows("latency ms, derived from timestamps", stats.derived)
    lines.append("")
    lines += _latency_rows("latency ms, from stage lines", stats.staged)
    lines += ["", "per day: date dictations transcribed restarts repetitive drops stalls"]
    for day in sorted(stats.per_day):
        d = stats.per_day[day]
        restarts = sum(d[name] for name in _AUTO_RESTARTS)
        drops = sum(d[name] for name in _DROPS)
        lines.append(
            f"  {day} {max(d['recording_started'] - restarts, 0):>4} {d['transcribed']:>4}"
            f" {restarts:>4} {d['repetitive_discard']:>4} {drops:>4} {d['stall']:>4}"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", type=date.fromisoformat, required=True)
    parser.add_argument("--until", type=date.fromisoformat, required=True)
    parser.add_argument("--log", type=Path, help="default: daemon.log in the config dir")
    args = parser.parse_args(argv)
    if args.since > args.until:
        parser.error("--since must not be after --until")
    log = args.log or default_log()
    with log.open(encoding="utf-8", errors="replace") as handle:
        stats = analyse(handle, args.since, args.until)
    print(render(stats, args.since, args.until))
    return 0


if __name__ == "__main__":
    sys.exit(main())
