"""Resolve host-local voice assets and call optional local engines."""

from __future__ import annotations

import asyncio
from pathlib import Path

from sevn.paths import Paths
from sevn.voice.provision import KOKORO, WHISPER, VoiceUnavailable, verify_assets
from sevn.voice.stt import WhisperBackend
from sevn.voice.tts import KokoroBackend


def model_root() -> Path:
    return Paths.from_env().home / "models"


async def transcribe(audio: bytes, encoding: str) -> str:
    folder = model_root() / "whisper-small"
    await asyncio.to_thread(verify_assets, folder, WHISPER)
    return await WhisperBackend(folder).transcribe(audio, encoding)


async def synthesize(text: str) -> bytes:
    folder = model_root() / "kokoro"
    await asyncio.to_thread(verify_assets, folder, KOKORO)
    return await KokoroBackend(folder / KOKORO[0].filename, folder / KOKORO[1].filename).speak(text)


__all__ = ["VoiceUnavailable", "model_root", "synthesize", "transcribe"]
