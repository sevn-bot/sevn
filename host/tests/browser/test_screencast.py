"""CDP screencast to the ``stream`` channel (plan 0060 D5, W3).

Each JPEG frame travels as one 0050 D8 stream: ``stream.open`` (kind
``browser.screencast``, meta with bot, view, seq, size and mime), binary chunks
(``0x10`` + stream id + at most ``CHUNK_BYTES``), then ``stream.close`` with
reason ``complete``. A slow client gets the newest frame, never a backlog.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from fakes.fake_cdp import FakeCDPServer

START_PARAMS = {
    "format": "jpeg",
    "quality": 60,
    "maxWidth": 1280,
    "maxHeight": 800,
    "everyNthFrame": 1,
}


def _jpeg(index: int, size: int = 40_000) -> bytes:
    marker = f"frame-{index:03d}|".encode()
    body = (marker * (size // len(marker) + 1))[:size]
    return b"\xff\xd8\xff\xe0" + body + b"\xff\xd9"


class Wire:
    """Collects what the screencast sends and reassembles frames per stream."""

    def __init__(self) -> None:
        self.sent: list[str | bytes] = []
        self.gate: asyncio.Event | None = None

    async def send(self, frame: str | bytes) -> None:
        if self.gate is not None:
            await self.gate.wait()
        self.sent.append(frame)

    def frames(self) -> list[tuple[dict[str, Any], bytes]]:
        from sevn.protocol.streams import CHUNK_BYTES, decode_chunk

        opened: dict[UUID, dict[str, Any]] = {}
        chunks: dict[UUID, bytearray] = {}
        done: list[tuple[dict[str, Any], bytes]] = []
        for item in self.sent:
            if isinstance(item, bytes):
                decoded = decode_chunk(item)
                assert decoded is not None, "binary frame without the 0x10 stream header"
                stream_id, payload = decoded
                assert stream_id in opened, "chunk before stream.open"
                assert len(payload) <= CHUNK_BYTES
                chunks[stream_id].extend(payload)
                continue
            control = json.loads(item)
            stream_id = UUID(control["stream_id"])
            if control["t"] == "stream.open":
                opened[stream_id] = control
                chunks[stream_id] = bytearray()
            elif control["t"] == "stream.close":
                assert control["reason"] == "complete"
                done.append((opened.pop(stream_id), bytes(chunks.pop(stream_id))))
        return done


async def _screencast(
    fake_cdp: FakeCDPServer, wire: Wire
) -> tuple[Any, Any, Callable[[], Awaitable[None]]]:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.screencast import Screencast

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    session = CDPSession(conn, "S1", target_id="t1")
    cast = Screencast(session, wire.send, bot_id="bot_view", view_id="view_1")

    async def close() -> None:
        await conn.close()

    return cast, conn, close


async def _push(fake_cdp: FakeCDPServer, index: int) -> None:
    await fake_cdp.push_event(
        "Page.screencastFrame",
        {
            "data": base64.b64encode(_jpeg(index)).decode(),
            "metadata": {"deviceWidth": 1280, "deviceHeight": 800, "timestamp": float(index)},
            "sessionId": index,
        },
        session_id="S1",
    )


async def _settle(predicate: Callable[[], bool], timeout_s: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


@pytest.mark.xfail(strict=False, reason="green after W3")
async def test_screencast_starts_with_d5_parameters(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.screencast import SCREENCAST_KIND

    assert SCREENCAST_KIND == "browser.screencast"
    wire = Wire()
    cast, _conn, close = await _screencast(fake_cdp, wire)
    try:
        await cast.start()
        [start] = fake_cdp.sent("Page.startScreencast")
        assert start["params"] == START_PARAMS
        assert start["sessionId"] == "S1"
        await cast.stop()
        [stop] = fake_cdp.sent("Page.stopScreencast")
        assert stop["sessionId"] == "S1"
    finally:
        await close()


@pytest.mark.xfail(strict=False, reason="green after W3")
async def test_screencast_frame_uses_stream_framing_and_acks(fake_cdp: FakeCDPServer) -> None:
    from sevn.contracts.frames import StreamOpen

    wire = Wire()
    cast, _conn, close = await _screencast(fake_cdp, wire)
    try:
        await cast.start()
        await _push(fake_cdp, 1)
        await _settle(lambda: len(wire.frames()) == 1)
        [(opened, data)] = wire.frames()
        StreamOpen.model_validate(opened)
        assert opened["kind"] == "browser.screencast"
        meta = opened["meta"]
        assert meta["bot_id"] == "bot_view"
        assert meta["view_id"] == "view_1"
        assert meta["mime"] == "image/jpeg"
        assert (meta["width"], meta["height"]) == (1280, 800)
        assert isinstance(meta["seq"], int)
        assert data == _jpeg(1)
        assert sum(1 for item in wire.sent if isinstance(item, bytes)) >= 3
        await _settle(lambda: len(fake_cdp.sent("Page.screencastFrameAck")) == 1)
        [ack] = fake_cdp.sent("Page.screencastFrameAck")
        assert ack["params"] == {"sessionId": 1}
        assert ack["sessionId"] == "S1"
    finally:
        await close()


@pytest.mark.xfail(strict=False, reason="green after W3")
async def test_screencast_frames_on_stream_latest_wins(fake_cdp: FakeCDPServer) -> None:
    """While the client is slow, only the newest pending frame is kept."""
    wire = Wire()
    wire.gate = asyncio.Event()
    cast, _conn, close = await _screencast(fake_cdp, wire)
    try:
        await cast.start()
        for index in range(1, 11):
            await _push(fake_cdp, index)
            await asyncio.sleep(0.01)
        await _settle(lambda: len(fake_cdp.sent("Page.screencastFrameAck")) == 10)
        wire.gate.set()
        await _settle(lambda: any(data == _jpeg(10) for _meta, data in wire.frames()))
        await asyncio.sleep(0.2)
        delivered = [data for _meta, data in wire.frames()]
        order = [next(i for i in range(1, 11) if data == _jpeg(i)) for data in delivered]
        assert order[-1] == 10
        assert order == sorted(order)
        assert len(order) < 10, f"a slow client got a backlog: {order}"
        seqs = [meta["meta"]["seq"] for meta, _data in wire.frames()]
        assert seqs == sorted(set(seqs))
    finally:
        await close()


@pytest.mark.xfail(strict=False, reason="green after W3")
async def test_frames_after_stop_are_not_forwarded(fake_cdp: FakeCDPServer) -> None:
    wire = Wire()
    cast, _conn, close = await _screencast(fake_cdp, wire)
    try:
        await cast.start()
        await _push(fake_cdp, 1)
        await _settle(lambda: len(wire.frames()) == 1)
        await cast.stop()
        await _push(fake_cdp, 2)
        await asyncio.sleep(0.2)
        assert len(wire.frames()) == 1
    finally:
        await close()


@pytest.mark.xfail(strict=False, reason="green after W3")
def test_view_methods_are_owner_only() -> None:
    """Viewing and driving a bot's browser is owner scope (D5, D6)."""
    import importlib

    from sevn.protocol.registry import _registry

    importlib.import_module("sevn.api.browser")
    for name in ("browser.view.open", "browser.view.close", "browser.input", "browser.assist.done"):
        assert name in _registry, name
        assert _registry[name].scope == "owner", name
