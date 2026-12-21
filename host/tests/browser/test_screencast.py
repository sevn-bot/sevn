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


async def test_multiple_views_share_one_cdp_screencast(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.screencast import Screencast

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    page_session = CDPSession(conn, "S1", target_id="t1")
    first_wire = Wire()
    second_wire = Wire()
    first = Screencast(page_session, first_wire.send, bot_id="bot_view", view_id="view_1")
    second = Screencast(page_session, second_wire.send, bot_id="bot_view", view_id="view_2")
    try:
        await first.start()
        await _push(fake_cdp, 1)
        await _settle(lambda: len(first_wire.frames()) == 1)
        await second.start()
        await _settle(lambda: len(second_wire.frames()) == 1)
        assert len(fake_cdp.sent("Page.startScreencast")) == 1

        await _push(fake_cdp, 2)
        await _settle(lambda: len(first_wire.frames()) == 2 and len(second_wire.frames()) == 2)
        await first.stop()
        assert fake_cdp.sent("Page.stopScreencast") == []
        await _push(fake_cdp, 3)
        await _settle(lambda: len(second_wire.frames()) == 3)
        assert len(first_wire.frames()) == 2

        await second.stop()
        assert len(fake_cdp.sent("Page.stopScreencast")) == 1
    finally:
        await first.stop()
        await second.stop()
        await conn.close()


async def test_stale_view_stop_racing_reopen_leaves_new_view_live(
    fake_cdp: FakeCDPServer,
) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.screencast import Screencast

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    page_session = CDPSession(conn, "S1", target_id="t1")
    old_wire = Wire()
    new_wire = Wire()
    old = Screencast(page_session, old_wire.send, bot_id="bot_view", view_id="view_1")
    new = Screencast(page_session, new_wire.send, bot_id="bot_view", view_id="view_2")
    try:
        await old.start()
        await asyncio.gather(old.stop(), new.start())
        await _push(fake_cdp, 1)
        await _settle(lambda: len(new_wire.frames()) == 1)
        commands = [
            str(item.get("method"))
            for item in fake_cdp.received
            if item.get("method") in {"Page.startScreencast", "Page.stopScreencast"}
        ]
        assert commands[-1] == "Page.startScreencast", commands
    finally:
        await old.stop()
        await new.stop()
        await conn.close()


async def test_closing_session_stops_its_views_for_reconnect(
    fake_cdp: FakeCDPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed session tears down its screencast so a reconnect can view cleanly."""
    import sevn.api.browser as browser_api
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.contracts.methods import (
        BrowserViewCloseParams,
        BrowserViewOpenParams,
    )
    from sevn.protocol.session import Session

    class Pipe:
        def __init__(self) -> None:
            self.closed: list[tuple[int, str]] = []

        async def send_text(self, text: str) -> None:
            _ = text

        async def recv_text(self) -> str:
            await asyncio.Future()
            return ""

        async def send_bytes(self, data: bytes) -> None:
            _ = data

        async def recv_frame(self) -> str | bytes:
            await asyncio.Future()
            return b""

        async def close(self, code: int, reason: str) -> None:
            self.closed.append((code, reason))

    def session() -> Session:
        ctx = Session.for_test(scope="owner")
        ctx._connection = Pipe()
        ctx._queue_limit = 100
        return ctx

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    cdp = CDPSession(conn, "S1", target_id="t1")

    async def known(_bot_id: str) -> None:
        return None

    async def view_session(_bot_id: str) -> CDPSession:
        return cdp

    monkeypatch.setattr(browser_api, "_known_bot", known)
    monkeypatch.setattr(browser_api, "view_session", view_session)
    first = session()
    second = session()
    try:
        opened = await browser_api.browser_view_open(
            first, BrowserViewOpenParams(bot_id="bot_view")
        )
        assert opened.view_id is not None
        assert opened.view_id in browser_api._views
        assert (
            await browser_api.browser_view_close(
                second, BrowserViewCloseParams(view_id=opened.view_id)
            )
        ).closed is False

        await fake_cdp.push_event(
            "Page.screencastFrame",
            {
                "data": base64.b64encode(_jpeg(1)).decode(),
                "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
                "sessionId": 1,
            },
            session_id="S1",
        )
        await _settle(lambda: len(first._pending) > 0)
        await first.close(1000, "closed")
        assert opened.view_id not in browser_api._views
        assert fake_cdp.sent("Page.stopScreencast")

        # The old session no longer receives frames; a new session can open and view.
        before = len(first._pending)
        await fake_cdp.push_event(
            "Page.screencastFrame",
            {
                "data": base64.b64encode(_jpeg(2)).decode(),
                "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
                "sessionId": 2,
            },
            session_id="S1",
        )
        await asyncio.sleep(0.1)
        assert len(first._pending) == before

        reopened = await browser_api.browser_view_open(
            second, BrowserViewOpenParams(bot_id="bot_view")
        )
        assert reopened.view_id is not None and reopened.view_id != opened.view_id
        await fake_cdp.push_event(
            "Page.screencastFrame",
            {
                "data": base64.b64encode(_jpeg(3)).decode(),
                "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
                "sessionId": 3,
            },
            session_id="S1",
        )
        await _settle(lambda: len(second._pending) > 0)
        assert reopened.view_id in browser_api._views
    finally:
        if not first.closed:
            await first.close(1000, "closed")
        if not second.closed:
            await second.close(1000, "closed")
        for view_id in list(browser_api._views):
            await browser_api._stop(view_id)
        await conn.close()


async def test_input_uses_view_page_not_new_active_tab(
    fake_cdp: FakeCDPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.api.browser as browser_api
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.contracts.methods import (
        BrowserInputParams,
        BrowserViewCloseParams,
        BrowserViewOpenParams,
    )
    from sevn.protocol.session import Session

    class Pipe:
        async def send_text(self, text: str) -> None:
            _ = text

        async def recv_text(self) -> str:
            await asyncio.Future()
            return ""

        async def send_bytes(self, data: bytes) -> None:
            _ = data

        async def recv_frame(self) -> str | bytes:
            await asyncio.Future()
            return b""

        async def close(self, code: int, reason: str) -> None:
            _ = (code, reason)

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    viewed = CDPSession(conn, "S-old", target_id="t-old")
    active = CDPSession(conn, "S-new", target_id="t-new")
    current = viewed

    async def known(_bot_id: str) -> None:
        return None

    async def view_session(_bot_id: str) -> CDPSession:
        return current

    async def enabled(_bot_id: str) -> None:
        return None

    monkeypatch.setattr(browser_api, "_known_bot", known)
    monkeypatch.setattr(browser_api, "view_session", view_session)
    monkeypatch.setattr(browser_api, "require_browser_enabled", enabled)
    monkeypatch.setattr(browser_api, "is_interactive", lambda _bot_id: True)
    ctx = Session.for_test(scope="owner")
    ctx._connection = Pipe()
    ctx._queue_limit = 100
    opened = await browser_api.browser_view_open(ctx, BrowserViewOpenParams(bot_id="bot_view"))
    try:
        assert opened.view_id is not None
        current = active
        await browser_api.browser_input(
            ctx, BrowserInputParams(bot_id="bot_view", type="click", x=10, y=20)
        )
        sent = fake_cdp.sent("Input.dispatchMouseEvent")
        assert sent and all(item["sessionId"] == "S-old" for item in sent), sent
        assert all(item["sessionId"] != "S-new" for item in sent)
    finally:
        if opened.view_id is not None:
            await browser_api.browser_view_close(
                ctx, BrowserViewCloseParams(view_id=opened.view_id)
            )
        await ctx.close(1000, "closed")
        await conn.close()


def test_view_methods_are_owner_only() -> None:
    """Viewing and driving a bot's browser is owner scope (D5, D6)."""
    import importlib

    from sevn.protocol.registry import _registry

    importlib.import_module("sevn.api.browser")
    for name in ("browser.view.open", "browser.view.close", "browser.input", "browser.assist.done"):
        assert name in _registry, name
        assert _registry[name].scope == "owner", name
