"""Stream a local synthesized Opus response over the session."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sevn.contracts.frames import StreamClose, StreamOpen, dump
from sevn.protocol.streams import CHUNK_BYTES, encode_chunk


async def stream_reply(
    stream_id: UUID,
    text: str,
    *,
    synthesize: Callable[[str], Awaitable[bytes]],
    send: Callable[[str | bytes], Awaitable[None]],
) -> None:
    audio = await synthesize(text)
    await send(
        dump(
            StreamOpen(
                t="stream.open",
                stream_id=stream_id,
                kind="voice.speak",
                meta={"encoding": "opus", "mime": "audio/ogg;codecs=opus"},
            )
        )
    )
    for offset in range(0, len(audio), CHUNK_BYTES):
        await send(encode_chunk(stream_id, audio[offset : offset + CHUNK_BYTES]))
    await send(dump(StreamClose(t="stream.close", stream_id=stream_id, reason="complete")))
