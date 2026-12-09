"""Local Kokoro ONNX text-to-speech, encoded as Ogg Opus."""

from __future__ import annotations

import asyncio
import importlib
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Protocol, cast

from sevn.voice.provision import VoiceUnavailable


class KokoroEngine(Protocol):
    def create(self, text: str, voice: str, *, lang: str) -> tuple[object, int]: ...


@lru_cache(maxsize=1)
def _engine(model: Path, voices: Path) -> KokoroEngine:
    engine = importlib.import_module("kokoro_onnx")
    kokoro = engine.Kokoro(str(model), str(voices))
    # The pinned quantized graph exposes the transformers-style input names.
    if "input_ids" in {item.name for item in kokoro.sess.get_inputs()}:
        numpy = importlib.import_module("numpy")

        def create_audio(phonemes: str, voice: object, speed: float) -> tuple[object, int]:
            tokens = numpy.array(
                kokoro.tokenizer.tokenize(phonemes[: engine.MAX_PHONEME_LENGTH]),
                dtype=numpy.int64,
            )
            style = numpy.asarray(voice)[len(tokens)]
            inputs = {
                "input_ids": numpy.array([[0, *tokens, 0]], dtype=numpy.int64),
                "style": numpy.asarray(style, dtype=numpy.float32),
                "speed": numpy.asarray([speed], dtype=numpy.float32),
            }
            return kokoro.sess.run(None, inputs)[0], int(engine.SAMPLE_RATE)

        kokoro._create_audio = create_audio
    return cast(KokoroEngine, kokoro)


def _ogg_opus(audio: object, sample_rate: int) -> bytes:
    av = importlib.import_module("av")
    numpy = importlib.import_module("numpy")
    samples = numpy.asarray(audio, dtype=numpy.float32).reshape(1, -1)
    output = BytesIO()
    with av.open(output, mode="w", format="ogg") as container:
        stream = container.add_stream("libopus", rate=sample_rate)
        stream.layout = "mono"
        frame_size = sample_rate // 50
        for offset in range(0, samples.shape[1], frame_size):
            data = numpy.ascontiguousarray(samples[:, offset : offset + frame_size])
            frame = av.AudioFrame.from_ndarray(data, format="flt", layout="mono")
            frame.sample_rate = sample_rate
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return output.getvalue()


class KokoroBackend:
    def __init__(self, model: Path, voices: Path) -> None:
        self._model = model
        self._voices = voices

    async def speak(self, text: str) -> bytes:
        try:
            return await asyncio.to_thread(self._speak, text)
        except Exception as exc:
            raise VoiceUnavailable("engine_error") from exc

    def _speak(self, text: str) -> bytes:
        audio, rate = _engine(self._model, self._voices).create(text, "af_heart", lang="en-us")
        return _ogg_opus(audio, rate)
