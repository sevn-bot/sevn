"""Live view of a bot's tab: CDP screencast frames on the ``stream`` channel (plan 0060 D5).

``Page.startScreencast`` (JPEG, quality 60, at most 1280 by 800, every frame) pushes
``Page.screencastFrame`` events. Each one is acked at once, so Chrome keeps
painting, and the newest frame waits in a one-slot buffer. A single sender task
writes it as one 0050 D8 stream: ``stream.open`` (kind ``browser.screencast``),
binary chunks of at most ``CHUNK_BYTES``, then ``stream.close`` (``complete``).
While the viewer is slow, newer frames replace the pending one (latest wins).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final
from uuid import uuid4

from sevn.browser.cdp import CDPError, CDPMessage, CDPSession
from sevn.browser.cdp.protocol import as_int, as_object, as_str
from sevn.contracts.frames import StreamClose, StreamOpen, dump
from sevn.log import logger
from sevn.protocol.streams import CHUNK_BYTES, encode_chunk

SCREENCAST_KIND: Final[str] = "browser.screencast"
FRAME_MIME: Final[str] = "image/jpeg"
START_PARAMS: Final[CDPMessage] = {
    "format": "jpeg",
    "quality": 60,
    "maxWidth": 1280,
    "maxHeight": 800,
    "everyNthFrame": 1,
}

type FrameSender = Callable[[str | bytes], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _Frame:
    data: bytes
    width: int
    height: int


class Screencast:
    """One viewer's screencast of one page session."""

    def __init__(
        self,
        session: CDPSession,
        send: FrameSender,
        *,
        bot_id: str,
        view_id: str,
        on_end: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self._send = send
        self._bot_id = bot_id
        self._view_id = view_id
        self._on_end = on_end
        self._latest: _Frame | None = None
        self._ready = asyncio.Event()
        self._seq = 0
        self._pump: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def session(self) -> CDPSession:
        return self._session

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def view_id(self) -> str:
        return self._view_id

    async def start(self) -> None:
        """Listen for frames, then ask Chrome to start casting."""
        if self._pump is not None or self._stopped:
            return
        self._pump = asyncio.create_task(self._run(), name=f"screencast:{self._view_id}")
        try:
            await _subscribe(self)
        except BaseException:
            self._halt()
            await self._cancel_pump()
            raise

    async def stop(self) -> None:
        """Stop forwarding at once; Chrome stops only when the last viewer leaves."""
        if self._stopped:
            return
        self._halt()
        await self._cancel_pump()
        await _unsubscribe(self)

    async def _cancel_pump(self) -> None:
        pump = self._pump
        self._pump = None
        if pump is not None and pump is not asyncio.current_task():
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump

    def _halt(self) -> None:
        self._stopped = True
        self._latest = None
        self._ready.set()

    def offer(self, frame: _Frame) -> None:
        if self._stopped:
            return
        self._latest = frame
        self._ready.set()

    async def _run(self) -> None:
        try:
            while True:
                await self._ready.wait()
                self._ready.clear()
                if self._stopped:
                    return
                frame = self._latest
                self._latest = None
                if frame is not None:
                    await self._deliver(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a viewer that went away ends its view
            logger.info(
                "browser view {view_id} ended: {error}",
                view_id=self._view_id,
                error=type(exc).__name__,
            )
            self._halt()
            await _unsubscribe(self)
            if self._on_end is not None:
                self._on_end()

    async def _deliver(self, frame: _Frame) -> None:
        self._seq += 1
        stream_id = uuid4()
        await self._send(
            dump(
                StreamOpen(
                    t="stream.open",
                    stream_id=stream_id,
                    kind=SCREENCAST_KIND,
                    meta={
                        "bot_id": self._bot_id,
                        "view_id": self._view_id,
                        "mime": FRAME_MIME,
                        "width": frame.width,
                        "height": frame.height,
                        "seq": self._seq,
                    },
                )
            )
        )
        for offset in range(0, len(frame.data), CHUNK_BYTES):
            await self._send(encode_chunk(stream_id, frame.data[offset : offset + CHUNK_BYTES]))
        closed = StreamClose(t="stream.close", stream_id=stream_id, reason="complete")
        await self._send(dump(closed))


class _Shared:
    """One page's CDP screencast, shared by every viewer on that page."""

    def __init__(self, session: CDPSession) -> None:
        self.session = session
        self.viewers: set[Screencast] = set()
        self.lock = asyncio.Lock()
        self.dispose: Callable[[], None] | None = None
        self.started = False
        self.last: _Frame | None = None

    async def on_frame(self, message: CDPMessage) -> None:
        params = as_object(message.get("params"))
        ack_id = params.get("sessionId")
        frame = _decode(params)
        if frame is not None:
            self.last = frame
            for viewer in list(self.viewers):
                viewer.offer(frame)
        # Chrome sends the next frame only after an ack; ack even a frame that is dropped.
        if isinstance(ack_id, int):
            with contextlib.suppress(CDPError, RuntimeError, ConnectionError, TimeoutError):
                await self.session.send("Page.screencastFrameAck", {"sessionId": ack_id})


_SHARED: dict[CDPSession, _Shared] = {}


async def _subscribe(cast: Screencast) -> None:
    session = cast.session
    while True:
        shared = _SHARED.get(session)
        if shared is None:
            shared = _Shared(session=session)
            _SHARED[session] = shared
        async with shared.lock:
            if _SHARED.get(session) is not shared:
                continue
            if shared.dispose is None:
                dispose = session.on("Page.screencastFrame", shared.on_frame)
                try:
                    await session.send("Page.startScreencast", dict(START_PARAMS))
                except BaseException:
                    dispose()
                    if not shared.viewers and _SHARED.get(session) is shared:
                        _SHARED.pop(session, None)
                    raise
                shared.dispose = dispose
                shared.started = True
            shared.viewers.add(cast)
            if shared.last is not None:
                cast.offer(shared.last)
            return


async def _unsubscribe(cast: Screencast) -> None:
    session = cast.session
    while True:
        shared = _SHARED.get(session)
        if shared is None:
            return
        async with shared.lock:
            if _SHARED.get(session) is not shared:
                continue
            if cast not in shared.viewers:
                return
            shared.viewers.discard(cast)
            if shared.viewers:
                return
            dispose = shared.dispose
            shared.dispose = None
            shared.last = None
            _SHARED.pop(session, None)
            if dispose is not None:
                dispose()
            if shared.started:
                shared.started = False
                with contextlib.suppress(CDPError, RuntimeError, ConnectionError, TimeoutError):
                    await session.send("Page.stopScreencast", timeout=5.0)
            return


def _decode(params: CDPMessage) -> _Frame | None:
    try:
        data = base64.b64decode(as_str(params.get("data")), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data:
        return None
    metadata = as_object(params.get("metadata"))
    return _Frame(
        data=data,
        width=_dimension(metadata.get("deviceWidth")),
        height=_dimension(metadata.get("deviceHeight")),
    )


def _dimension(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        return round(value)
    return as_int(value) or 0


__all__ = ["FRAME_MIME", "SCREENCAST_KIND", "START_PARAMS", "Screencast"]
