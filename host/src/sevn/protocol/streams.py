"""Bounded, per-session binary streams multiplexed on a WebSocket."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sevn.contracts.errors import JsonObject, ProtocolError

CHUNK_KIND = 0x10
CHUNK_HEADER = 17
CHUNK_BYTES = 16 * 1024
_MAX_STREAMS = 4
_MAX_STREAM_BYTES = 16 * 1024 * 1024


def encode_chunk(stream_id: UUID, payload: bytes) -> bytes:
    return bytes((CHUNK_KIND,)) + stream_id.bytes + payload


def decode_chunk(frame: bytes) -> tuple[UUID, bytes] | None:
    if len(frame) < CHUNK_HEADER or frame[0] != CHUNK_KIND:
        return None
    return UUID(bytes=frame[1:CHUNK_HEADER]), frame[CHUNK_HEADER:]


@dataclass
class InputStream:
    kind: str
    meta: JsonObject
    audio: bytearray = field(default_factory=bytearray)
    complete: bool = False


class Streams:
    def __init__(self) -> None:
        self._inputs: dict[UUID, InputStream] = {}

    def open(self, stream_id: UUID, kind: str, meta: JsonObject) -> bool:
        if stream_id in self._inputs or len(self._inputs) >= _MAX_STREAMS:
            return False
        self._inputs[stream_id] = InputStream(kind=kind, meta=meta)
        return True

    def append(self, stream_id: UUID, chunk: bytes) -> bool:
        """Return false if the receiver discarded an oversized stream."""
        incoming = self._inputs.get(stream_id)
        if incoming is None or incoming.complete:
            return True
        if len(incoming.audio) + len(chunk) > _MAX_STREAM_BYTES:
            self._inputs.pop(stream_id, None)
            return False
        incoming.audio.extend(chunk)
        return True

    def close(self, stream_id: UUID, reason: str) -> None:
        incoming = self._inputs.get(stream_id)
        if incoming is not None:
            if reason == "complete":
                incoming.complete = True
            else:
                self._inputs.pop(stream_id, None)

    def consume(self, stream_id: UUID, kind: str) -> InputStream:
        incoming = self._inputs.get(stream_id)
        if incoming is None or not incoming.complete or incoming.kind != kind:
            raise ProtocolError(
                "invalid_params", "stream is missing, incomplete, or has the wrong kind"
            )
        return self._inputs.pop(stream_id)

    def clear(self) -> None:
        self._inputs.clear()
