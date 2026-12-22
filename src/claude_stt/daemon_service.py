"""Runtime daemon service for claude-stt."""

from __future__ import annotations

import logging
import queue
import signal
import subprocess
import threading
import time
import traceback
from typing import Optional

import numpy as np

from . import history
from .config import Config
from .engine_factory import build_engine
from .prompt import PromptRefresher
from .formatter import fix_transcription_errors, format_paragraphs
from .engines import STTEngine
from .daemon_stages import (
    FAILED_HINT, NO_AUDIO_HINT, NO_SPEECH_HINT, QUEUE_FULL_HINT, REPETITIVE_HINT,
    TOO_QUIET_HINT, TOO_SHORT_HINT, WAKEUP_HINT,
    DictationStagesMixin, dictation_id_of,
)
from .dictation_log import DictationLog
from .errors import EngineError, HotkeyError, RecorderError, RepetitiveOutputError
from .hotkey import HotkeyListener
from .keyboard import output_text
from .recorder import AudioRecorder, RecorderConfig
from .daemon_audio import AudioRecoveryMixin
from .daemon_overlay import OverlayMixin
from .daemon_undo import UndoHotkeyMixin
from .sounds import play_sound
from .undo import UndoTracker
from .window import get_active_window, WindowInfo


class STTDaemon(OverlayMixin, UndoHotkeyMixin, AudioRecoveryMixin, DictationStagesMixin):
    """Main daemon that coordinates all STT components."""

    def __init__(self, config: Optional[Config] = None):
        """Initialize the daemon; load the config from file if None."""
        self.config = (config or Config.load()).validate()
        self._running = False

        # Components
        self._recorder: Optional[AudioRecorder] = None
        self._engine: Optional[STTEngine] = None
        self._prompt = PromptRefresher(self.config)
        self._hotkey: Optional[HotkeyListener] = None
        self._recording = False  # after _hotkey: the setter arms Esc cancel
        self._undo: Optional[UndoTracker] = None
        self._transcribing = False

        # Recording state
        self._record_start_time: float = 0
        self._last_start_attempt: float = 0.0  # debounce double hotkey events
        self._last_duration_s: float = 0.0
        self._original_window: Optional[WindowInfo] = None
        self._pre_record_volume: int | None = None
        # Overlay subprocess
        self._overlay_proc: Optional[subprocess.Popen] = None
        # Threading
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._transcribe_queue: "queue.Queue[Optional[tuple[object, Optional[WindowInfo]]]]" = (
            queue.Queue(maxsize=2)
        )
        self._transcribe_thread: Optional[threading.Thread] = None
        self._logger = logging.getLogger(__name__)
        # Stage lines and stall watchdog (#85 AC-1, AC-2)
        self._dictation_log = DictationLog()
        self._dictation_id: Optional[str] = None

    def _init_components(self) -> bool:
        """Initialize all components.

        Returns:
            True if all components initialized successfully.
        """
        try:
            self._recorder = AudioRecorder(
                RecorderConfig(
                    sample_rate=self.config.sample_rate,
                    max_recording_seconds=self.config.max_recording_seconds,
                    device=self.config.audio_device,
                )
            )
            if not self._recorder.is_available():
                raise RecorderError("No audio input device available")

            # Log audio device
            try:
                import sounddevice as sd
                if self.config.audio_device is not None:
                    device_info = sd.query_devices(self.config.audio_device)
                    self._logger.info("Audio input: [%s] %s", self.config.audio_device, device_info['name'])
                else:
                    device_info = sd.query_devices(kind='input')
                    self._logger.info("Audio input: %s (default)", device_info['name'])
            except Exception:
                pass

            self._engine = build_engine(self.config)
            if not self._engine.is_available():
                raise EngineError(
                    "STT engine not available. Run setup to install dependencies."
                )

            self._hotkey = HotkeyListener(
                hotkey=self.config.hotkey,
                on_start=self._on_recording_start,
                on_stop=self._on_recording_stop,
                mode=self.config.mode,
                on_cancel=self._on_recording_cancel,
            )
            self._setup_undo()
        except (RecorderError, EngineError, HotkeyError) as exc:
            self._logger.error("%s", exc)
            return False

        self._start_transcription_worker()
        return True

    def _start_transcription_worker(self) -> None:
        if self._transcribe_thread is not None:
            return

        self._transcribe_thread = threading.Thread(
            target=self._transcribe_worker,
            name="claude-stt-transcribe",
            daemon=True,
        )
        self._transcribe_thread.start()

    def _transcribe_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._transcribe_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if item is None:
                break

            self._transcribing = True
            try:
                self._process_transcription(item)
            except Exception as exc:
                self._log_error_without_message(
                    "Unhandled error in transcription worker, thread kept alive", exc
                )
                self._discard(dictation_id_of(item), "error", FAILED_HINT)
            finally:
                self._transcribing = False

    def _log_error_without_message(self, message: str, exc: BaseException) -> None:
        """Log type name and stack frames, never the exception's str or args.

        Exception messages on the transcription path can carry transcript
        text, and daemon.log must never hold any (#47 AC-13).
        """
        frames = "".join(traceback.format_tb(exc.__traceback__))
        self._logger.error("%s (%s)\n%s", message, type(exc).__name__, frames)

    def _process_transcription(self, item) -> None:
        """Process one queue item: (audio, window_info[, dictation id])."""
        audio, window_info = item[0], item[1]
        dictation_id = dictation_id_of(item)
        if not self._engine:
            return
        self._dictation_log.mark(dictation_id, "transcribe_start")

        rms = np.sqrt(np.mean(audio**2))
        db = 20 * np.log10(max(rms, 1e-10))
        duration_s = len(audio) / self.config.sample_rate
        if db < self.config.min_audio_db:
            # Short + quiet = mic wakeup artifact, not a real recording. It
            # used to restart the recording silently, which looked like a
            # hang (#85 AC-3): end the dictation and say why instead.
            if duration_s < 1.5:
                self._logger.info(
                    "Mic wakeup artifact (%.1fs, %.1f dB) — dictation discarded",
                    duration_s, db,
                )
                self._dictation_log.mark(dictation_id, "transcribe_end")
                self._discard(dictation_id, "mic_wakeup", WAKEUP_HINT)
                return
            self._logger.info(
                "Skipping: audio too quiet (%.1f dB < %.1f dB threshold)",
                db, self.config.min_audio_db,
            )
            self._dictation_log.mark(dictation_id, "transcribe_end")
            self._discard(dictation_id, "too_quiet", TOO_QUIET_HINT)
            return

        self._logger.info("Transcribing audio (%d samples, %.1f dB)...", len(audio), db)
        try:
            self._prompt.refresh(self._engine)  # reloads corrections and vocabulary
            text = self._engine.transcribe(audio, self.config.sample_rate)
        except RepetitiveOutputError:
            self._dictation_log.mark(dictation_id, "transcribe_end")
            self._discard(dictation_id, "repetitive", REPETITIVE_HINT)
            return
        except Exception as exc:
            self._log_error_without_message("Transcription failed", exc)
            self._dictation_log.mark(dictation_id, "transcribe_end")
            self._discard(dictation_id, "failed", FAILED_HINT)
            return
        self._dictation_log.mark(dictation_id, "transcribe_end")

        text = text.strip()
        if not text:
            self._logger.info("No speech detected")
            self._discard(dictation_id, "no_speech", NO_SPEECH_HINT)
            return

        text = fix_transcription_errors(text, self.config.corrections)
        text = format_paragraphs(text)

        word_count = len(text.split())
        # Never log transcript text: the log is not covered by private mode
        # or history deletion.
        self._logger.info("Transcribed %d words", word_count)
        private = history.private_mode_active()
        start = self._undo.begin_insert() if self._undo else None
        inserted = output_text(text, window_info, self.config, private=private)
        if not inserted:
            self._logger.warning("Failed to output transcription")
            done = "HINT Could not insert text"  # never claim words that did not arrive
        else:
            done = f"DONE {word_count} {inserted.mode}"
            if self._undo:
                # In-memory only; undo keeps working in private mode.
                self._undo.record(inserted, start)
        if private:
            self._logger.info("Private mode on: transcription not added to history")
        else:
            self._append_history(text, self._last_duration_s, db)
        self._overlay_send(done)
        # After undo, history and overlay, so the output stall limit covers them.
        self._dictation_log.mark(dictation_id, "output_done")
        self._dictation_log.end(dictation_id, "inserted" if inserted else "output_failed")

    def _append_history(self, text: str, duration_s: float, db: float) -> None:
        """Append transcription to history file, keeping last 100 entries."""
        from datetime import datetime
        entry = {
            "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "text": text,
            "duration_s": round(float(duration_s), 1),
            "db": round(float(db), 1),
            "words": len(text.split()),
        }
        history.append_entry(entry)

    def _mute_system_audio(self) -> None:
        """Mute system output and store original volume for restore."""
        try:
            result = subprocess.run(
                ["osascript", "-e", "output volume of (get volume settings)"],
                capture_output=True, text=True, timeout=1,
            )
            self._pre_record_volume = int(result.stdout.strip())
            subprocess.run(
                ["osascript", "-e", "set volume output muted true"],
                capture_output=True, timeout=1,
            )
        except Exception:
            self._logger.debug("Failed to mute system audio", exc_info=True)
            self._pre_record_volume = None

    def _restore_system_audio(self) -> None:
        """Restore system output volume after recording."""
        if self._pre_record_volume is None:
            return
        try:
            subprocess.run(
                ["osascript", "-e", f"set volume output volume {self._pre_record_volume}"],
                capture_output=True, timeout=1,
            )
            subprocess.run(
                ["osascript", "-e", "set volume output muted false"],
                capture_output=True, timeout=1,
            )
        except Exception:
            self._logger.debug("Failed to restore system audio", exc_info=True)
        finally:
            self._pre_record_volume = None

    def _on_recording_start(self):
        """Called when recording should start."""
        with self._lock:
            if self._recording:
                return
            now = time.time()
            if now - self._last_start_attempt < 0.5:
                return
            self._last_start_attempt = now

            # Before _recording: the main loop's max time check reads both
            # without the lock and must never see the previous start time (#90).
            self._record_start_time = now
            self._recording = True
            self._dictation_id = self._dictation_log.begin(self._hotkey_received_at())
            # Play start sound BEFORE muting so it's audible
            if self.config.sound_effects:
                play_sound("start")
            if self.config.mute_on_record:
                self._mute_system_audio()
            self._record_start_time = time.time()  # measure from after the start sound

            # Capture the active window
            self._original_window = get_active_window()

            # Start recording
            if self._recorder and self._recorder.start():
                self._logger.info("Recording started")
                self._dictation_log.mark(self._dictation_id, "capture_started")
                self._overlay_send(self._overlay_recording_command())
            else:
                self._recording = False
                self._report_no_input()
                self._dictation_log.end(self._dictation_id, "no_input")

    def _on_recording_stop(self):
        """Called when recording should stop."""
        audio = None
        window_info = None
        dictation_id = self._dictation_id
        if self._recording:  # before the lock, so a held lock shows as a stall
            self._dictation_log.mark(dictation_id, "hotkey_stop")
        with self._lock:
            if not self._recording:
                return

            self._recording = False
            if self.config.mute_on_record:
                self._restore_system_audio()
            elapsed = time.time() - self._record_start_time
            self._last_duration_s = elapsed

            if elapsed < self.config.min_recording_seconds:
                self._logger.info(
                    "Skipping: recording too short (%.1fs < %.1fs threshold) — dictation discarded",
                    elapsed, self.config.min_recording_seconds,
                )
                # Used to restart silently, which looked like a hang (#85).
                if self._recorder:
                    self._recorder.stop()
                self._dictation_log.mark(dictation_id, "capture_stopped")
                self._discard(dictation_id, "too_short", TOO_SHORT_HINT)
                return

            # Stop recording
            if self._recorder:
                audio = self._recorder.stop()
            self._dictation_log.mark(dictation_id, "capture_stopped")
            window_info = self._original_window

            self._last_stop_time = time.time()
            self._logger.info("Recording stopped (%.1fs)", elapsed)
            if self.config.sound_effects:
                play_sound("stop")
            self._overlay_send("TRANSCRIBING")

        # Transcribe outside the lock
        if audio is not None and len(audio) > 0:
            try:
                self._transcribe_queue.put_nowait((audio, window_info, dictation_id))
            except queue.Full:
                self._logger.warning("Dropping transcription; queue is full")
                self._discard(dictation_id, "dropped", QUEUE_FULL_HINT)
        else:
            # No audio captured — common cause: wrong default input device,
            # disconnected mic, or PaMacCore stream error. Logged so the
            # user can spot input-routing issues without UI silence.
            self._logger.warning(
                "No audio captured from recorder (recording was %.1fs); "
                "check default input device",
                self._last_duration_s,
            )
            self._discard(dictation_id, "no_audio", NO_AUDIO_HINT)
            self._reopen_after_empty_recording()

    def _check_max_recording_time(self) -> None:
        """Check if max recording time has been reached."""
        if not self._recording:
            return

        elapsed = time.time() - self._record_start_time
        max_seconds = self.config.max_recording_seconds

        # Warning at 30 seconds before max
        if max_seconds > 30 and max_seconds - 30 <= elapsed < max_seconds - 29:
            if self.config.sound_effects:
                play_sound("warning")

        if elapsed >= max_seconds:
            self._logger.info(
                "Recording stop reason=max_time elapsed=%.0fs max=%ds", elapsed, max_seconds
            )
            self._on_recording_stop()

    def run(self):
        """Run the daemon main loop."""
        self._logger.info("claude-stt daemon starting...")
        self._logger.info("Hotkey: %s", self.config.hotkey)
        self._logger.info("Engine: %s", self.config.engine)
        self._logger.info("Mode: %s", self.config.mode)

        if not self._init_components():
            raise SystemExit(1)

        # Load the model
        self._logger.info("Loading STT model...")
        if not self._engine.load_model():
            self._logger.error("Failed to load STT model")
            raise SystemExit(1)

        self._logger.info("Model loaded. Ready for voice input.")

        # Pre-warm the audio stream so the hardware buffer is ready before
        # the first F1 press. Without this, the first recording captures
        # zero-filled frames from an uninitialised PortAudio buffer.
        if self._recorder:
            self._record_default_input()
            self._recorder.prewarm()

        # Start overlay indicator
        self._start_overlay()

        # Start hotkey listener
        if not self._hotkey.start():
            self._logger.error("Failed to start hotkey listener")
            raise SystemExit(1)
        self._start_stall_watchdog()

        self._running = True

        # Handle shutdown signals
        def shutdown(signum, frame):
            self._logger.info("Shutting down...")
            self._running = False

        def toggle_recording(signum, frame):
            if self._recording:
                self._logger.info("SIGUSR1: stopping recording")
                self._on_recording_stop()
            else:
                self._logger.info("SIGUSR1: starting recording")
                self._on_recording_start()

        try:
            signal.signal(signal.SIGINT, shutdown)
            signal.signal(signal.SIGTERM, shutdown)
            if hasattr(signal, "SIGUSR1"):
                signal.signal(signal.SIGUSR1, toggle_recording)
            else:
                self._logger.debug("SIGUSR1 not supported on this platform")
        except Exception:
            self._logger.debug("Signal handlers unavailable", exc_info=True)

        # Main loop
        try:
            while self._running:
                self._check_max_recording_time()
                self._overlay_push_level()
                self._check_audio_stream()
                self._check_default_input()
                time.sleep(0.1)
        finally:
            self.stop()

    def stop(self):
        """Stop the daemon."""
        self._running = False
        self._stop_event.set()

        try:
            self._transcribe_queue.put_nowait(None)
        except queue.Full:
            pass

        if self._transcribe_thread:
            self._transcribe_thread.join(timeout=1.0)
            if self._transcribe_thread.is_alive():
                self._logger.warning("Transcribe thread did not exit cleanly")

        if self._recording and self._recorder:
            self._recorder.stop()

        if self._recorder:
            self._recorder.close()

        if self._hotkey:
            self._hotkey.stop()

        self._stop_overlay()

        self._logger.info("claude-stt daemon stopped.")
