"""Whisper STT engine using faster-whisper."""

from __future__ import annotations

import logging
import os
from typing import Optional

import numpy as np

_whisper_available = False
_WhisperModel = None
_download_model = None

try:
    from faster_whisper import WhisperModel as _WhisperModel
    from faster_whisper.utils import download_model as _download_model

    _whisper_available = True
except ImportError:
    pass


class WhisperEngine:
    """Whisper speech-to-text engine backed by faster-whisper."""

    def __init__(
        self,
        model_name: str = "medium",
        device: Optional[str] = None,
        compute_type: Optional[str] = None,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ):
        self.model_name = model_name
        self.device = device or os.environ.get("CLAUDE_STT_WHISPER_DEVICE", "cpu")
        self.compute_type = compute_type or os.environ.get(
            "CLAUDE_STT_WHISPER_COMPUTE_TYPE",
            "int8",
        )
        self.language = language or os.environ.get("CLAUDE_STT_LANGUAGE")
        self.initial_prompt = initial_prompt or os.environ.get("CLAUDE_STT_INITIAL_PROMPT")
        self._model: Optional[object] = None
        self._logger = logging.getLogger(__name__)

    def is_available(self) -> bool:
        return _whisper_available

    def is_model_cached(self) -> bool:
        if os.path.isdir(self.model_name):
            return True
        if _download_model is None:
            return False
        try:
            snapshot = _download_model(self.model_name, local_files_only=True)
        except Exception:
            # Not cached, or not a known model size or repo id.
            return False
        # The snapshot folder exists as soon as the first file finished, so an
        # interrupted download must not count. Vocabulary is .txt or .json.
        present = set(os.listdir(snapshot))
        return {"config.json", "model.bin", "tokenizer.json"} <= present and bool(
            {"vocabulary.txt", "vocabulary.json"} & present
        )

    def load_model(self) -> bool:
        if not self.is_available():
            return False
        if self._model is not None:
            return True
        try:
            self._model = _WhisperModel(
                self.model_name,
                device=self.device,
                compute_type=self.compute_type,
            )
            return True
        except Exception:
            self._logger.exception("Failed to load Whisper model")
            return False

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        if not self.load_model():
            return ""
        try:
            if audio.dtype != np.float32:
                audio = audio.astype(np.float32)
            transcribe_kwargs = {}
            if self.language:
                transcribe_kwargs["language"] = self.language
            # The env prompt is the fallback here too: the daemon may set
            # initial_prompt to None when the config has no prompt (#51).
            prompt = self.initial_prompt or os.environ.get("CLAUDE_STT_INITIAL_PROMPT")
            if prompt:
                transcribe_kwargs["initial_prompt"] = prompt
            segments, _info = self._model.transcribe(audio, **transcribe_kwargs)
            text = " ".join(segment.text.strip() for segment in segments)
            return text.strip()
        except Exception as exc:
            # Type only: the message can carry recognized text (#47 AC-13).
            self._logger.error("Whisper transcription failed (%s)", type(exc).__name__)
            return ""
