"""Browser-level CDP connection: command correlation and an event bus.

One :class:`CDPConnection` owns a single channel to Chrome's browser target: a
``--remote-debugging-pipe`` pair (NUL-delimited JSON) or a WebSocket to
``ws://127.0.0.1:<port>/devtools/browser/<id>``. Page and iframe targets are reached
over the same channel through flattened ``sessionId`` routing, never per-tab sockets.
Commands are correlated by a monotonic ``id``; events are demultiplexed by
``sessionId`` (absent means browser-level).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import Awaitable, Callable
from typing import Final, Protocol

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from sevn.browser.cdp.protocol import CDPError, CDPMessage, as_int, as_object, as_str
from sevn.log import logger

DEFAULT_TIMEOUT: Final[float] = 30.0
# DOM and screenshot replies exceed the 1 MiB websockets default.
_MAX_MESSAGE: Final[int] = 256 * 1024 * 1024
_PIPE_CHUNK: Final[int] = 1 << 16

type EventCallback = Callable[[CDPMessage], Awaitable[None] | None]


class Transport(Protocol):
    """One message channel to Chrome."""

    async def send(self, text: str) -> None: ...

    async def recv(self) -> str | None:
        """The next message, or ``None`` once the channel is closed."""
        ...

    async def close(self) -> None: ...


class WebSocketTransport:
    """CDP over a WebSocket (``--remote-debugging-port``)."""

    def __init__(self, ws: ClientConnection) -> None:
        self._ws = ws

    async def send(self, text: str) -> None:
        try:
            await self._ws.send(text)
        except ConnectionClosed as exc:
            raise RuntimeError("CDP connection closed") from exc

    async def recv(self) -> str | None:
        try:
            raw = await self._ws.recv()
        except ConnectionClosed:
            return None
        return raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")

    async def close(self) -> None:
        await self._ws.close()


class PipeTransport:
    """CDP over ``--remote-debugging-pipe``: NUL-terminated JSON on two pipes."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._buffer = bytearray()

    async def send(self, text: str) -> None:
        if self._writer.is_closing():
            raise RuntimeError("CDP connection closed")
        try:
            self._writer.write(text.encode("utf-8") + b"\0")
            await self._writer.drain()
        except (ConnectionError, OSError) as exc:
            raise RuntimeError("CDP connection closed") from exc

    async def recv(self) -> str | None:
        while True:
            end = self._buffer.find(b"\0")
            if end >= 0:
                message = bytes(self._buffer[:end])
                del self._buffer[: end + 1]
                return message.decode("utf-8", errors="replace")
            try:
                chunk = await self._reader.read(_PIPE_CHUNK)
            except (ConnectionError, OSError):
                return None
            if not chunk:
                return None
            self._buffer.extend(chunk)

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self._writer.wait_closed()


class CDPConnection:
    """A single browser-level CDP channel with id/future command correlation.

    :meth:`close` drops the channel only; stopping Chrome is the launcher's job.
    """

    def __init__(self, transport: Transport, url: str) -> None:
        self._transport = transport
        self._url = url
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[CDPMessage]] = {}
        self._listeners: dict[str, list[EventCallback]] = {}
        self._waiters: list[tuple[asyncio.Future[CDPMessage], Callable[[CDPMessage], bool]]] = []
        self._closed = False
        self._shut = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._reader: asyncio.Task[None] = asyncio.ensure_future(self._read_loop())

    @property
    def url(self) -> str:
        """Where this connection points (a ``ws://`` URL or ``pipe:``)."""
        return self._url

    @property
    def closed(self) -> bool:
        """``True`` after :meth:`close` or once the channel drops."""
        return self._closed

    @classmethod
    async def connect(cls, ws_url: str) -> CDPConnection:
        """Open a WebSocket to a browser debugger URL."""
        try:
            ws = await connect(ws_url, max_size=_MAX_MESSAGE, open_timeout=DEFAULT_TIMEOUT)
        except (OSError, InvalidHandshake, InvalidURI, TimeoutError) as exc:
            raise RuntimeError(f"failed to open the CDP WebSocket: {exc}") from exc
        return cls(WebSocketTransport(ws), ws_url)

    @classmethod
    def over_pipe(cls, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> CDPConnection:
        """Wrap Chrome's ``--remote-debugging-pipe`` streams."""
        return cls(PipeTransport(reader, writer), "pipe:")

    async def send(
        self,
        method: str,
        params: CDPMessage | None = None,
        *,
        session_id: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 — per-command CDP deadline
    ) -> CDPMessage:
        """Send one command and return its ``result``.

        Raises :class:`CDPError` on an error reply, :class:`RuntimeError` when the
        connection is closed, and :class:`TimeoutError` when no reply arrives.
        """
        if self._closed:
            raise RuntimeError("CDP connection is closed")
        msg_id = next(self._ids)
        payload: CDPMessage = {"id": msg_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        future: asyncio.Future[CDPMessage] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._transport.send(json.dumps(payload))
            reply = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            raise TimeoutError(f"CDP command timed out after {timeout}s: {method}") from None
        finally:
            self._pending.pop(msg_id, None)
        if "error" in reply:
            error = as_object(reply["error"])
            raise CDPError(
                method,
                code=as_int(error.get("code")),
                message=as_str(error.get("message")),
                data=error.get("data"),
            )
        return as_object(reply.get("result"))

    def on(self, method: str, callback: EventCallback) -> Callable[[], None]:
        """Call ``callback`` for every ``method`` event (``"*"`` for all). Returns a disposer."""
        self._listeners.setdefault(method, []).append(callback)

        def dispose() -> None:
            handlers = self._listeners.get(method)
            if handlers and callback in handlers:
                handlers.remove(callback)

        return dispose

    async def wait_for(
        self,
        method: str,
        *,
        predicate: Callable[[CDPMessage], bool] | None = None,
        timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 — per-command CDP deadline
        session_id: str | None = None,
    ) -> CDPMessage:
        """The next ``method`` event (from ``session_id`` when given) matching ``predicate``."""
        future: asyncio.Future[CDPMessage] = asyncio.get_running_loop().create_future()

        def match(message: CDPMessage) -> bool:
            if message.get("method") != method:
                return False
            if session_id is not None and message.get("sessionId") != session_id:
                return False
            return predicate(message) if predicate is not None else True

        entry = (future, match)
        self._waiters.append(entry)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            raise TimeoutError(f"timed out after {timeout}s waiting for {method}") from None
        finally:
            with contextlib.suppress(ValueError):
                self._waiters.remove(entry)

    async def _read_loop(self) -> None:
        try:
            while (raw := await self._transport.recv()) is not None:
                try:
                    decoded: object = json.loads(raw)
                except ValueError:
                    continue
                message = as_object(decoded)
                msg_id = as_int(message.get("id"))
                if msg_id is not None:
                    future = self._pending.get(msg_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                if message:
                    self._dispatch(message)
        finally:
            self._fail_pending()

    def _dispatch(self, message: CDPMessage) -> None:
        for future, match in list(self._waiters):
            if not future.done() and match(message):
                future.set_result(message)
        method = as_str(message.get("method"))
        callbacks = [*self._listeners.get(method, ()), *self._listeners.get("*", ())]
        for callback in callbacks:
            try:
                result = callback(message)
            except Exception:  # noqa: BLE001 — one bad listener must not stop the demux
                logger.opt(exception=True).warning(
                    "CDP listener failed for {method}", method=method
                )
                continue
            if result is not None:
                task = asyncio.ensure_future(_run_listener(result, method))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    def _fail_pending(self) -> None:
        self._closed = True
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(RuntimeError("CDP connection closed"))
        self._pending.clear()
        for future, _match in list(self._waiters):
            if not future.done():
                future.set_exception(RuntimeError("CDP connection closed"))
        self._waiters.clear()

    async def close(self) -> None:
        """Close the channel and stop the reader. Never stops Chrome itself."""
        if self._shut:
            return
        self._shut = True
        self._closed = True
        with contextlib.suppress(ConnectionClosed, ConnectionError, OSError, RuntimeError):
            await self._transport.close()
        if not self._reader.done():
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
        self._fail_pending()


async def _run_listener(result: Awaitable[None], method: str) -> None:
    try:
        await result
    except Exception:  # noqa: BLE001 — a failed async listener is logged, not raised
        logger.opt(exception=True).warning("CDP listener failed for {method}", method=method)


__all__ = ["DEFAULT_TIMEOUT", "CDPConnection", "EventCallback", "PipeTransport", "Transport"]
