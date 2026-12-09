"""Binary stream framing and socket isolation."""

from importlib import import_module
from uuid import uuid4

import pytest
from support.routines import open_rpc, rpc

pytestmark = pytest.mark.xfail(strict=False, reason="green after W4: stream framing")


def test_stream_open_binary_close_roundtrip(host_app: tuple) -> None:
    _, token, client = host_app
    stream = uuid4()
    with client.websocket_connect("/ws") as ws:
        open_rpc(ws, token)
        ws.send_json(
            {
                "t": "stream.open",
                "stream_id": str(stream),
                "kind": "voice.transcribe",
                "meta": {"encoding": "pcm"},
            }
        )
        ws.send_bytes(bytes([0x10]) + stream.bytes + b"\x00\x01\x00\x02")
        ws.send_json({"t": "stream.close", "stream_id": str(stream), "reason": "complete"})
        streams = import_module("sevn.protocol.streams")
        assert (
            streams.encode_chunk(stream, b"\x00\x01\x00\x02")
            == bytes([0x10]) + stream.bytes + b"\x00\x01\x00\x02"
        )
        assert streams.decode_chunk(streams.encode_chunk(stream, b"test")) == (stream, b"test")
        assert "e" not in rpc(ws, "system.ping", note="stream remains connected")


def test_unknown_stream_id_dropped(host_app: tuple) -> None:
    _, token, client = host_app
    with client.websocket_connect("/ws") as ws:
        open_rpc(ws, token)
        ws.send_bytes(bytes([0x10]) + uuid4().bytes + b"discard this")
        assert "e" not in rpc(ws, "system.ping", note="stream remains connected")
