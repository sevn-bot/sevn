"""Local faster-whisper speech transcription."""

from __future__ import annotations

import asyncio
import importlib
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Protocol, cast

from sevn.voice.provision import VoiceUnavailable


class Segment(Protocol):
    text: str


class WhisperModel(Protocol):
    def transcribe(self, audio: object) -> tuple[object, object]: ...


@lru_cache(maxsize=1)
def _model(path: Path) -> WhisperModel:
    engine = importlib.import_module("faster_whisper")
    return cast(
        WhisperModel,
        engine.WhisperModel(str(path), device="cpu", compute_type="int8", local_files_only=True),
    )


class WhisperBackend:
    def __init__(self, model: Path) -> None:
        self._model = model

    async def transcribe(self, audio: bytes, encoding: str = "opus") -> str:
        try:
            return await asyncio.to_thread(self._transcribe, audio, encoding)
        except Exception as exc:
            raise VoiceUnavailable("engine_error") from exc

    def _transcribe(self, audio: bytes, encoding: str) -> str:
        source: object = BytesIO(audio)
        if encoding == "pcm":
            numpy = importlib.import_module("numpy")
            source = numpy.frombuffer(audio, dtype="<i2").astype("float32") / 32768
        segments, _ = _model(self._model).transcribe(source)
        return " ".join(segment.text.strip() for segment in cast("list[Segment]", segments)).strip()
