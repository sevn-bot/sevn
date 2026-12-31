"""sevn-link supervisor and Unix-socket bridge (plan 0065 D2, D3)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import sevn
from sevn.config import Settings
from sevn.log import logger
from sevn.paths import Paths
from sevn.protocol.errors import Scope
from sevn.protocol.session import Session
from sevn.runtime.installs import runtimes_root
from sevn.transports.base import ConnectionClosed
from sevn.transports.edge import (
    accept_edge_hook,
    fetch_turn_credentials,
    verify_peer_hello,
    verify_presence,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from sevn.identity.pairing import EdgePairing
    from sevn.protocol.hub import Hub

MAX_FRAME_BYTES = 2 * 1024 * 1024
HELLO_VERSION = 1
KIND_CONN_OPEN = 0x01
KIND_CONN_TEXT = 0x02
KIND_CONN_BINARY = 0x03
KIND_CONN_CLOSE = 0x04
KIND_SIGNAL = 0x10
KIND_METRICS = 0x20
KIND_EDGE_REQUEST = 0x30
KIND_EDGE_RESPONSE = 0x31
KIND_HELLO = 0x7F

RESTART_MIN_S = 0.5
RESTART_MAX_S = 30.0
_RESTART_STABLE_S = 10.0
EDGE_PAIR_DELIVERY_TIMEOUT_S = 10.0
EDGE_PAIR_SETTLE_ATTEMPTS = 3
EDGE_PAIR_SETTLE_RETRY_S = 0.05


class LinkError(Exception):
    """Base error for the sevn-link bridge."""


class LinkUnavailable(LinkError):
    """sevn-link is disabled, not connected, or has gone away."""


class LinkSignallingError(LinkError):
    """A signalling call had no matching connection or timed out."""


class ScreenAttachError(LinkError):
    """The sidecar or capture backend refused to start screen video."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _frame_bytes(kind: int, payload: dict[str, object]) -> bytes:
    body = bytes((kind,)) + json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise LinkError(f"frame too large: {len(body)} > {MAX_FRAME_BYTES}")
    return len(body).to_bytes(4, "big") + body


async def _read_frame(reader: asyncio.StreamReader) -> tuple[int, dict[str, object]] | None:
    try:
        prefix = await reader.readexactly(4)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    size = int.from_bytes(prefix, "big")
    if size > MAX_FRAME_BYTES:
        raise LinkError(f"frame too large: {size} > {MAX_FRAME_BYTES}")
    if size < 1:
        raise LinkError("empty frame")
    try:
        body = await reader.readexactly(size)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    kind = body[0]
    try:
        payload = json.loads(body[1:].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LinkError(f"invalid frame payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise LinkError("frame payload is not an object")
    return kind, cast("dict[str, object]", payload)


def binary_path(settings: Settings) -> Path | None:
    """The configured or managed sevn-link binary for screenshot/capture probes."""
    return _resolve_binary(settings, Paths.from_env())


def _resolve_binary(settings: Settings, paths: Paths) -> Path | None:
    if settings.link.binary is not None:
        return settings.link.binary
    env_binary = os.environ.get("SEVN_LINK__BINARY")
    if env_binary:
        return Path(env_binary)
    for candidate in (
        runtimes_root(settings) / "sevn-link" / "sevn-link",
        paths.home / "runtimes" / "sevn-link" / "sevn-link",
        Path(sevn.__file__).resolve().parent / "sevn-link",
    ):
        if candidate.is_file():
            return candidate
    return None


type _QueueItem = (
    tuple[Literal["text"], str]
    | tuple[Literal["binary"], bytes]
    | tuple[Literal["close"], int, str]
)


class LinkConnection:
    """One WebRTC peer exposed as a protocol ``Connection``."""

    def __init__(self, conn_id: str, supervisor: LinkSupervisor) -> None:
        self.conn_id = conn_id
        self._supervisor = supervisor
        self._queue: asyncio.Queue[_QueueItem] = asyncio.Queue()
        self._closed = False
        self._close_sent = False
        self._code = 1000
        self._reason = ""

    @property
    def closed(self) -> bool:
        return self._closed

    async def send_text(self, text: str) -> None:
        if self._closed:
            raise ConnectionClosed(self._code, self._reason)
        try:
            await self._supervisor.send_conn_text(self.conn_id, text)
        except LinkUnavailable as exc:
            self._mark(1006, "link gone")
            raise ConnectionClosed(self._code, self._reason) from exc

    async def send_bytes(self, data: bytes) -> None:
        if self._closed:
            raise ConnectionClosed(self._code, self._reason)
        channel: str | None = None
        if len(data) >= 17 and data[0] == 0x10:
            import uuid

            stream_id = str(uuid.UUID(bytes=data[1:17]))
            channel = f"stream:{stream_id}"
        try:
            await self._supervisor.send_conn_binary(self.conn_id, data, channel)
        except LinkUnavailable as exc:
            self._mark(1006, "link gone")
            raise ConnectionClosed(self._code, self._reason) from exc

    async def recv_frame(self) -> str | bytes:
        while True:
            if self._closed and self._queue.empty():
                raise ConnectionClosed(self._code, self._reason)
            item = await self._queue.get()
            match item:
                case ("text", text):
                    return text
                case ("binary", data):
                    return data
                case ("close", code, reason):
                    self._mark(code, reason)
                    raise ConnectionClosed(code, reason)

    async def recv_text(self) -> str:
        frame = await self.recv_frame()
        if isinstance(frame, bytes):
            await self.close(1002, "protocol error")
            raise ConnectionClosed(1002, "protocol error")
        return frame

    async def close(self, code: int, reason: str) -> None:
        if self._closed:
            return
        self._mark(code, reason)
        if not self._close_sent:
            self._close_sent = True
            with suppress(LinkError):
                await self._supervisor.send_conn_close(self.conn_id, code, reason)

    def feed_text(self, text: str) -> None:
        if not self._closed:
            self._queue.put_nowait(("text", text))

    def feed_binary(self, data: bytes) -> None:
        if not self._closed:
            self._queue.put_nowait(("binary", data))

    def feed_close(self, code: int, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._code = code
        self._reason = reason
        self._queue.put_nowait(("close", code, reason))

    def _mark(self, code: int, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._code = code
        self._reason = reason
        self._queue.put_nowait(("close", code, reason))


@dataclass
class _PendingOffer:
    conn_id: str
    session: Session
    future: asyncio.Future[dict[str, object]]
    scope: Scope
    loopback: bool
    device_id: str | None
    device_caps: tuple[str, ...]
    agui: bool


@dataclass
class _ConnectionRecord:
    connection: LinkConnection
    session: Session
    owner_id: int
    task: asyncio.Task[None] | None = None


@dataclass
class _PendingEdgePair:
    device_id: str
    ticket_id: str
    task: asyncio.Task[None] | None = None


class LinkSupervisor:
    """Owns ``$SEVN_HOME/run/link.sock`` and the supervised ``sevn-link`` child."""

    def __init__(self, *, paths: Paths, hub: Hub, settings: Settings) -> None:
        self.paths = paths
        self.hub = hub
        self.settings = settings
        self.socket_path = paths.run / "link.sock"
        self.binary = _resolve_binary(settings, paths)
        if settings.link.enabled is not None:
            self.enabled = settings.link.enabled
        else:
            self.enabled = sys.platform in {"darwin", "linux"} and self.binary is not None
        if self.enabled and self.binary is None:
            logger.warning("link enabled but the sevn-link binary was not found")
            self.enabled = False
        self._server: asyncio.AbstractServer | None = None
        self._raw_socket: socket.socket | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ready_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._stopping = False
        self._supervise_task: asyncio.Task[None] | None = None
        self._offers: dict[str, _PendingOffer] = {}
        self._screen_requests: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._connections: dict[str, _ConnectionRecord] = {}
        self._edge_url = settings.edge.url
        self._edge_key_path: Path | None = (
            paths.run / "link-edge.key" if settings.edge.url else None
        )
        self._session_conn: dict[int, str] = {}
        self._metrics: dict[str, dict[str, object]] = {}
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._edge_tasks: set[asyncio.Task[None]] = set()
        self._screen_tasks: set[asyncio.Task[None]] = set()
        self._pending_edge_pairs: dict[str, _PendingEdgePair] = {}
        self._edge_pair_steps: set[asyncio.Task[Any]] = set()

    @property
    def ready(self) -> bool:
        return (
            self._ready_event.is_set()
            and self._writer is not None
            and not self._writer.is_closing()
        )

    @property
    def sessions(self) -> dict[str, Session]:
        """Adopted protocol sessions by ``conn_id`` (used by tests and stats)."""
        return {conn_id: record.session for conn_id, record in self._connections.items()}

    def stats(self) -> list[dict[str, object]]:
        return [dict(value) for value in self._metrics.values()]

    async def _run_edge_pair_step[T](self, step: Coroutine[Any, Any, T]) -> T:
        """Finish ``step`` even when the caller is cancelled because the link dropped.

        Stopping between a pairing's commit and its bookkeeping would leave a device that
        nothing rolls back. ``stop`` waits for these steps.
        """
        task = asyncio.create_task(step)
        self._edge_pair_steps.add(task)
        task.add_done_callback(self._edge_pair_steps.discard)
        return await asyncio.shield(task)

    async def _complete_edge_pair(self, peer: str, hello: object) -> EdgePairing | None:
        """Store the pairing and start its delivery deadline; ``None`` is a refusal."""
        from sqlalchemy.exc import SQLAlchemyError

        from sevn.identity import pairing

        try:
            paired = await pairing.complete_edge(hello, identity=self.hub.identity)
        except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            logger.error("edge pairing failed")
            return None
        if paired is None:
            return None
        pending = _PendingEdgePair(device_id=paired.paired.device_id, ticket_id=paired.ticket_id)
        if self._remember_edge_pair(peer, pending):
            return paired
        logger.warning("edge pairing refused: peer id is already pairing")
        await self._rollback_edge_pair(pending)
        return None

    def _remember_edge_pair(self, peer: str, pending: _PendingEdgePair) -> bool:
        """Track a pairing until the edge settles it; ``False`` when ``peer`` is in use.

        The edge picks ``peer``, so a reused id must not replace a pairing that is waiting.
        """
        if peer in self._pending_edge_pairs:
            return False
        self._pending_edge_pairs[peer] = pending
        pending.task = asyncio.create_task(self._expire_edge_pair(peer, pending))
        return True

    async def _expire_edge_pair(self, peer: str, pending: _PendingEdgePair) -> None:
        try:
            await asyncio.sleep(EDGE_PAIR_DELIVERY_TIMEOUT_S)
        except asyncio.CancelledError:
            return
        if self._pending_edge_pairs.get(peer) is not pending:
            return
        del self._pending_edge_pairs[peer]
        await self._rollback_edge_pair(pending)

    async def _rollback_edge_pair(self, pending: _PendingEdgePair) -> None:
        from sqlalchemy.exc import SQLAlchemyError

        from sevn.identity import pairing

        for attempt in range(EDGE_PAIR_SETTLE_ATTEMPTS):
            try:
                rolled_back = await pairing.rollback_edge(
                    pending.device_id, pending.ticket_id, identity=self.hub.identity
                )
            except (SQLAlchemyError, OSError, ValueError):
                if attempt + 1 < EDGE_PAIR_SETTLE_ATTEMPTS:
                    await asyncio.sleep(EDGE_PAIR_SETTLE_RETRY_S)
                continue
            if rolled_back:
                logger.info("edge pairing response was not delivered; rolled back")
            return
        logger.error("edge pairing rollback failed; it is retried when the host restarts")

    async def _confirm_edge_pair(self, pending: _PendingEdgePair) -> None:
        from sqlalchemy.exc import SQLAlchemyError

        from sevn.identity import pairing

        for attempt in range(EDGE_PAIR_SETTLE_ATTEMPTS):
            try:
                if await pairing.confirm_edge(
                    pending.device_id, pending.ticket_id, identity=self.hub.identity
                ):
                    return
            except (SQLAlchemyError, OSError, ValueError):
                pass
            if attempt + 1 < EDGE_PAIR_SETTLE_ATTEMPTS:
                await asyncio.sleep(EDGE_PAIR_SETTLE_RETRY_S)
        logger.error("edge pairing confirmation failed")

    async def _recover_pending_edge_pairs(self) -> None:
        from sqlalchemy.exc import SQLAlchemyError

        from sevn.identity import pairing

        try:
            recovered = await pairing.recover_pending_edges(identity=self.hub.identity)
        except (SQLAlchemyError, OSError, ValueError):
            logger.error("edge pairing recovery failed")
            return
        if recovered:
            logger.warning("rolled back {} undelivered edge pairing(s)", recovered)

    async def _finish_edge_pair(self, peer: str, *, delivered: bool) -> None:
        pending = self._pending_edge_pairs.pop(peer, None)
        if pending is None:
            return
        task = pending.task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if delivered:
            await self._confirm_edge_pair(pending)
        else:
            await self._rollback_edge_pair(pending)

    async def _drain_pending_edge_pairs(self) -> None:
        for peer in list(self._pending_edge_pairs):
            await self._finish_edge_pair(peer, delivered=False)

    async def wait_ready(self, limit: float = 2.0) -> bool:
        if self.ready:
            return True
        try:
            async with asyncio.timeout(limit):
                await self._ready_event.wait()
        except TimeoutError:
            return False
        return self.ready

    async def start(self) -> None:
        # A crash can leave unconfirmed pairings behind even if the link is off now.
        await self._recover_pending_edge_pairs()
        if not self.enabled:
            return
        self._stopping = False
        await asyncio.to_thread(self._bind_socket)
        stale_key = self.paths.run / "link-edge.key"
        if self._edge_key_path is not None:
            await asyncio.to_thread(self._write_edge_key, self._edge_key_path)
        elif stale_key.exists():
            with suppress(FileNotFoundError):
                stale_key.unlink()
        raw_socket = self._raw_socket
        if raw_socket is None:
            raise LinkError("link socket was not bound")
        self._server = await asyncio.start_unix_server(self._on_client, sock=raw_socket)
        self._raw_socket = None
        self._supervise_task = asyncio.create_task(self._supervise())
        logger.info("link supervisor started", component="link")

    def _bind_socket(self) -> None:
        run = self.paths.run
        run.mkdir(mode=0o700, parents=True, exist_ok=True)
        run.chmod(0o700)
        path = self.socket_path
        if path.exists() or path.is_symlink():
            with suppress(FileNotFoundError):
                if stat.S_ISSOCK(path.lstat().st_mode):
                    path.unlink()
                else:
                    raise LinkError(f"{path} exists and is not a socket")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen(16)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self._raw_socket = sock

    async def stop(self) -> None:
        self._stopping = True
        if self._supervise_task is not None:
            self._supervise_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._supervise_task
            self._supervise_task = None
        await self._stop_process()
        if self._writer is not None:
            self._writer.close()
            with suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for record in list(self._connections.values()):
            if record.task is not None and not record.task.done():
                record.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await record.task
            await record.session.close(1000, "shutdown")
        for task in list(self._edge_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._edge_tasks.clear()
        await asyncio.gather(*self._screen_tasks, return_exceptions=True)
        await asyncio.gather(*self._edge_pair_steps, return_exceptions=True)
        await self._drain_pending_edge_pairs()
        self._connections.clear()
        for offer in list(self._offers.values()):
            if not offer.future.done():
                offer.future.set_exception(LinkUnavailable("link stopped"))
        self._offers.clear()
        with suppress(FileNotFoundError):
            if self.socket_path.exists() and stat.S_ISSOCK(self.socket_path.lstat().st_mode):
                self.socket_path.unlink()
        if self._edge_key_path is not None:
            with suppress(FileNotFoundError):
                self._edge_key_path.unlink()

    def _write_edge_key(self, path: Path) -> None:
        """Write the host signing seed for the supervised edge client (0600, run dir 0700)."""
        payload = (self.hub.identity.signing_seed_hex() + "\n").encode("ascii")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, payload)
        finally:
            os.close(descriptor)
        os.chmod(path, 0o600)

    async def _stop_process(self) -> None:
        process = self._process
        self._process = None
        if process is None or process.returncode is not None:
            return
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=self.settings.link.term_timeout)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()

    async def _supervise(self) -> None:
        backoff = RESTART_MIN_S
        while not self._stopping:
            if self.binary is None:
                return
            started = asyncio.get_running_loop().time()
            args = [
                str(self.binary),
                "--sock",
                str(self.socket_path),
                "--log-json",
            ]
            if self.settings.screen.enabled is False:
                args.extend(["--screen-source", "none"])
            elif self.settings.screen.test_pattern:
                args.extend(["--screen-source", "test-pattern"])
            if self._edge_url is not None and self._edge_key_path is not None:
                args.extend(
                    [
                        "--edge-url",
                        self._edge_url,
                        "--host-id",
                        self.hub.identity.host_id,
                        "--host-key-file",
                        str(self._edge_key_path),
                    ]
                )
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as exc:
                logger.error("could not start sevn-link: {error}", error=exc, component="link")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, RESTART_MAX_S)
                continue
            self._process = process
            stderr_task = (
                asyncio.create_task(self._read_stderr(process.stderr))
                if process.stderr is not None
                else None
            )
            code = await process.wait()
            if stderr_task is not None:
                stderr_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stderr_task
            if self._process is process:
                self._process = None
            if self._stopping:
                break
            if asyncio.get_running_loop().time() - started > _RESTART_STABLE_S:
                backoff = RESTART_MIN_S
            logger.warning(
                "sevn-link exited with code {code}; restarting in {delay:.1f}s",
                code=code,
                delay=backoff,
                component="link",
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, RESTART_MAX_S)

    async def _read_stderr(self, stream: asyncio.StreamReader) -> None:
        with suppress(asyncio.CancelledError, Exception):
            while True:
                raw = await stream.readline()
                if not raw:
                    return
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.bind(component="link").info(line)
                    continue
                if not isinstance(payload, dict):
                    logger.bind(component="link").info(line)
                    continue
                body = cast("dict[str, object]", payload)
                level = str(body.get("level", "INFO")).upper()
                if level not in {
                    "TRACE",
                    "DEBUG",
                    "INFO",
                    "SUCCESS",
                    "WARNING",
                    "ERROR",
                    "CRITICAL",
                }:
                    level = "INFO"
                if level == "SUCCESS":
                    level = "INFO"
                message = body.get("message") or body.get("msg") or line
                extra = {
                    key: value
                    for key, value in body.items()
                    if key not in {"level", "message", "msg", "timestamp", "time", "target"}
                }
                logger.bind(component="link", **extra).log(str(level), str(message))

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._writer is not None and not self._writer.is_closing():
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
            return
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        self._writer = writer
        try:
            await self._send_frame(KIND_HELLO, {"version": HELLO_VERSION})
            first = await _read_frame(reader)
            if first is None:
                return
            kind, payload = first
            version = payload.get("version")
            if kind != KIND_HELLO or not isinstance(version, int) or version != HELLO_VERSION:
                logger.warning(
                    "rejecting sevn-link bridge: bad hello (kind={kind}, version={version})",
                    kind=kind,
                    version=version,
                    component="link",
                )
                return
            self._ready_event.set()
            while True:
                frame = await _read_frame(reader)
                if frame is None:
                    break
                if frame[0] == KIND_HELLO:
                    continue
                await self._dispatch(frame[0], frame[1])
        except (LinkError, ConnectionError, OSError) as exc:
            logger.warning("link bridge connection failed: {error}", error=exc, component="link")
        finally:
            if self._writer is writer:
                self._writer = None
                self._ready_event.clear()
            for offer in list(self._offers.values()):
                if not offer.future.done():
                    offer.future.set_exception(LinkUnavailable("sevn-link disconnected"))
            self._offers.clear()
            for waiter in list(self._screen_requests.values()):
                if not waiter.done():
                    waiter.set_result(
                        {
                            "ok": False,
                            "error": {
                                "code": "link_unavailable",
                                "message": "sevn-link disconnected",
                            },
                        }
                    )
            self._screen_requests.clear()
            for record in list(self._connections.values()):
                record.connection.feed_close(1006, "link gone")
            self._metrics.clear()
            for edge_task in list(self._edge_tasks):
                edge_task.cancel()
            self._edge_tasks.clear()
            if task is not None:
                self._client_tasks.discard(task)
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _send_frame(self, kind: int, payload: dict[str, object]) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise LinkUnavailable("sevn-link is not connected")
        data = _frame_bytes(kind, payload)
        async with self._write_lock:
            writer.write(data)
            await writer.drain()

    async def offer(self, session: Session, sdp: str) -> dict[str, object]:
        if not self.ready and not await self.wait_ready():
            raise LinkUnavailable("sevn-link is not connected")
        conn_id = f"conn_{secrets.token_hex(8)}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, object]] = loop.create_future()
        scope = session.scope
        offer = _PendingOffer(
            conn_id=conn_id,
            session=session,
            future=future,
            scope=scope,
            loopback=session.loopback,
            device_id=session.device_id,
            device_caps=session.device_caps,
            agui=getattr(session, "_agui", False),
        )
        self._offers[conn_id] = offer
        self._session_conn[id(session)] = conn_id
        owner_id = id(session)
        session.on_close(lambda: self._close_session_conns(owner_id))
        try:
            await self._send_frame(
                KIND_SIGNAL,
                {"conn_id": conn_id, "json": {"kind": "offer", "sdp": sdp}},
            )
            return await asyncio.wait_for(future, timeout=10.0)
        except TimeoutError as exc:
            self._offers.pop(conn_id, None)
            raise LinkSignallingError("sevn-link did not answer the offer") from exc
        except LinkError:
            self._offers.pop(conn_id, None)
            raise

    async def candidate(
        self,
        session: Session,
        candidate: str,
        sdp_mid: str | None = None,
        sdp_mline_index: int | None = None,
    ) -> None:
        conn_id = self._conn_id_for(session)
        payload: dict[str, object] = {"kind": "candidate", "candidate": candidate}
        if sdp_mid is not None:
            payload["sdp_mid"] = sdp_mid
        if sdp_mline_index is not None:
            payload["sdp_mline_index"] = sdp_mline_index
        await self._send_frame(KIND_SIGNAL, {"conn_id": conn_id, "json": payload})

    async def screen_attach(self, session: Session, attach: bool) -> None:
        """Tell sevn-link that an owner-scoped screen session wants frames (plan 0075 D3).

        Attaching waits for the sidecar's capture-start response and raises
        :class:`ScreenAttachError` when capture cannot start (permission, asleep
        display, unsupported source or a dead peer).
        """
        if session.scope != "owner":
            if attach:
                raise ScreenAttachError("forbidden", "screen access requires the owner scope")
            return
        if self.settings.screen.enabled is False:
            if attach:
                raise ScreenAttachError("not_available", "screen capture is turned off")
            return
        conn_id = self._session_conn.get(id(session))
        if conn_id is None:
            conn_id = next(
                (cid for cid, record in self._connections.items() if record.session is session),
                None,
            )
        if conn_id is None:
            if attach:
                raise ScreenAttachError(
                    "not_available", "screen video requires an active sevn-link connection"
                )
            return
        if not attach:
            with suppress(LinkError):
                await self._send_frame(
                    KIND_SIGNAL,
                    {
                        "conn_id": conn_id,
                        "json": {"kind": "screen", "attach": False},
                    },
                )
            return
        request_id = f"screen_{secrets.token_hex(8)}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, object]] = loop.create_future()
        self._screen_requests[request_id] = future
        try:
            try:
                await self._send_frame(
                    KIND_SIGNAL,
                    {
                        "conn_id": conn_id,
                        "json": {
                            "kind": "screen",
                            "attach": True,
                            "request_id": request_id,
                        },
                    },
                )
            except (LinkError, OSError) as exc:
                raise ScreenAttachError(
                    "link_unavailable", f"screen video link is unavailable: {exc}"
                ) from exc
            try:
                body = await asyncio.wait_for(future, timeout=10.0)
            except TimeoutError as exc:
                raise ScreenAttachError(
                    "not_available", "screen capture did not start in time"
                ) from exc
        finally:
            self._screen_requests.pop(request_id, None)
        if body.get("ok") is True:
            return
        code = "not_available"
        message = "could not start screen capture"
        error = body.get("error")
        if isinstance(error, dict):
            detail = cast("dict[str, object]", error)
            raw_code = detail.get("code")
            raw_message = detail.get("message")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code
            if isinstance(raw_message, str) and raw_message:
                message = raw_message
        raise ScreenAttachError(code, message)

    async def close_session(self, session: Session) -> None:
        conn_id = self._session_conn.get(id(session))
        if conn_id is None:
            return
        with suppress(LinkError):
            await self._send_frame(
                KIND_CONN_CLOSE,
                {"conn_id": conn_id, "code": 1000, "reason": "closed"},
            )
        await self._close_conn(conn_id)

    async def _close_session_conns(self, owner_id: int) -> None:
        conn_ids = {
            conn_id for conn_id, record in self._connections.items() if record.owner_id == owner_id
        }
        conn_ids.update(
            conn_id for conn_id, offer in self._offers.items() if id(offer.session) == owner_id
        )
        for conn_id in conn_ids:
            with suppress(LinkError):
                await self._send_frame(
                    KIND_CONN_CLOSE,
                    {"conn_id": conn_id, "code": 1000, "reason": "closed"},
                )
            await self._close_conn(conn_id)

    def _conn_id_for(self, session: Session) -> str:
        conn_id = self._session_conn.get(id(session))
        if conn_id is None:
            raise LinkSignallingError("no link offer for this session")
        return conn_id

    async def send_conn_text(self, conn_id: str, text: str) -> None:
        await self._send_frame(KIND_CONN_TEXT, {"conn_id": conn_id, "text": text})

    async def send_conn_binary(self, conn_id: str, data: bytes, channel: str | None) -> None:
        import base64

        payload: dict[str, object] = {
            "conn_id": conn_id,
            "bytes": base64.b64encode(data).decode("ascii"),
        }
        if channel is not None:
            payload["channel"] = channel
        await self._send_frame(KIND_CONN_BINARY, payload)

    async def send_conn_close(self, conn_id: str, code: int, reason: str) -> None:
        await self._send_frame(
            KIND_CONN_CLOSE, {"conn_id": conn_id, "code": code, "reason": reason}
        )

    def _on_screen_lost(self, conn_id: str, body: dict[str, object]) -> None:
        """End the connection's video views: nothing is captured for them any more."""
        record = self._connections.get(conn_id)
        if record is None:
            return
        error = body.get("error")
        detail = cast("dict[str, object]", error) if isinstance(error, dict) else {}
        logger.warning("screen capture lost: {message}", message=str(detail.get("message", "")))
        from sevn.computer import screen as screen_service

        # Closing a view writes to the sidecar and the database, so the read loop goes on.
        task = asyncio.create_task(screen_service.end_video_sessions(record.session))
        self._screen_tasks.add(task)
        task.add_done_callback(self._screen_tasks.discard)

    async def _dispatch(self, kind: int, payload: dict[str, object]) -> None:
        conn_id = str(payload.get("conn_id", ""))
        if kind == KIND_SIGNAL:
            signal = payload.get("json")
            if not isinstance(signal, dict):
                return
            body = cast("dict[str, object]", signal)
            if body.get("kind") == "answer":
                offer = self._offers.get(conn_id)
                if offer is None or offer.future.done():
                    return
                sdp = body.get("sdp")
                raw_candidates = body.get("candidates", [])
                if not isinstance(sdp, str) or not isinstance(raw_candidates, list):
                    return
                candidates = [str(item) for item in cast("list[object]", raw_candidates)]
                offer.future.set_result({"answer_sdp": sdp, "candidates": candidates})
            elif body.get("kind") == "screen":
                request_id = body.get("request_id")
                if isinstance(request_id, str):
                    waiter = self._screen_requests.pop(request_id, None)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(body)
                elif body.get("lost") is True:
                    self._on_screen_lost(conn_id, body)
            return
        if kind == KIND_CONN_OPEN:
            await self._on_conn_open(conn_id, payload)
            return
        if kind == KIND_CONN_TEXT:
            record = self._connections.get(conn_id)
            text = payload.get("text")
            if record is not None and isinstance(text, str):
                record.connection.feed_text(text)
            return
        if kind == KIND_CONN_BINARY:
            record = self._connections.get(conn_id)
            encoded = payload.get("bytes")
            if record is not None and isinstance(encoded, str):
                import base64

                with suppress(ValueError):
                    record.connection.feed_binary(base64.b64decode(encoded))
            return
        if kind == KIND_CONN_CLOSE:
            record = self._connections.get(conn_id)
            code = payload.get("code", 1000)
            reason = payload.get("reason", "")
            if record is not None:
                record.connection.feed_close(
                    code if isinstance(code, int) else 1000,
                    reason if isinstance(reason, str) else "",
                )
            await self._close_conn(conn_id)
            return
        if kind == KIND_METRICS:
            report = payload.get("json")
            if isinstance(report, dict):
                connections = cast("dict[str, object]", report).get("connections")
                if isinstance(connections, list):
                    for item in cast("list[object]", connections):
                        if isinstance(item, dict):
                            entry = cast("dict[str, object]", item)
                            key = entry.get("conn_id")
                            if isinstance(key, str):
                                self._metrics[key] = dict(entry)
            return
        if kind == KIND_EDGE_REQUEST:
            task = asyncio.create_task(self._on_edge_request(payload))
            self._edge_tasks.add(task)
            task.add_done_callback(self._edge_tasks.discard)
            return

    async def _on_edge_request(self, payload: dict[str, object]) -> None:
        """Validate/relay one edge control request and answer the sidecar."""
        request_id = payload.get("id")
        kind = payload.get("kind")
        body = payload.get("payload")
        if (
            not isinstance(request_id, str)
            or not isinstance(kind, str)
            or not isinstance(body, dict)
        ):
            return
        request = cast("dict[str, object]", body)
        edge_pair_key: str | None = None
        host_id = self.hub.identity.host_id
        response: dict[str, object]
        if kind == "peer.hello":
            hello_value = request.get("hello")
            peer = request.get("peer")
            hello = (
                cast("dict[str, object]", hello_value) if isinstance(hello_value, dict) else None
            )
            valid = (
                isinstance(peer, str)
                and bool(peer)
                and hello is not None
                and await verify_peer_hello(host_id, hello)
            )
            turn: dict[str, object] | None = None
            if valid and self._edge_url is not None:
                turn = await fetch_turn_credentials(self.hub.identity, self._edge_url)
            if not valid:
                response = {"accept": False}
            elif turn is None:
                # A TURN credential fetch failure is transient retryable transport, not a
                # permanent device rejection.
                response = {"accept": False, "retry": True}
            else:
                response = {"accept": True, "turn": turn}
        elif kind == "hook":
            route_id = request.get("route_id")
            headers_value = request.get("headers")
            raw_body = request.get("body")
            headers = (
                cast("dict[str, object]", headers_value) if isinstance(headers_value, dict) else {}
            )
            if not isinstance(route_id, str) or not isinstance(raw_body, str):
                response = {
                    "status": 400,
                    "body": '{"error":"invalid_params"}',
                }
            else:
                response = await accept_edge_hook(self.hub, route_id, headers, raw_body)
        elif kind == "presence.query":
            device_id = request.get("device_id")
            ts = request.get("ts")
            nonce = request.get("nonce")
            sig = request.get("sig")
            online = (
                await verify_presence(
                    host_id,
                    device_id,
                    ts,
                    nonce,
                    sig,
                )
                if isinstance(device_id, str) and isinstance(sig, str)
                else False
            )
            response = {"online": online}
        elif kind == "pair.hello":
            peer_value = request.get("peer")
            peer_id = peer_value if isinstance(peer_value, str) and peer_value != "" else request_id
            paired = await self._run_edge_pair_step(
                self._complete_edge_pair(peer_id, request.get("hello"))
            )
            if paired is not None:
                edge_pair_key = peer_id
            response = (
                {"ok": True, "ct": paired.ct, "sig": paired.sig}
                if paired is not None
                else {"ok": False}
            )
        elif kind in {"pair.delivered", "pair.cancel"}:
            peer = request.get("peer")
            if isinstance(peer, str):
                await self._run_edge_pair_step(
                    self._finish_edge_pair(peer, delivered=kind == "pair.delivered")
                )
            response = {"ok": True}
        else:
            return
        try:
            await self._send_frame(
                KIND_EDGE_RESPONSE,
                {"id": request_id, "kind": kind, "payload": response},
            )
        except LinkUnavailable:
            if edge_pair_key is not None:
                await self._run_edge_pair_step(
                    self._finish_edge_pair(edge_pair_key, delivered=False)
                )
            return

    async def _on_conn_open(self, conn_id: str, payload: dict[str, object]) -> None:
        if payload.get("transport") in {"webrtc-edge", "edge"}:
            await self._on_edge_conn_open(conn_id, payload)
            return
        offer = self._offers.pop(conn_id, None)
        if offer is None:
            return
        if offer.session.closed:
            with suppress(LinkError):
                await self._send_frame(
                    KIND_CONN_CLOSE,
                    {"conn_id": conn_id, "code": 1000, "reason": "closed"},
                )
            return
        connection = LinkConnection(conn_id, self)
        adopted = Session.adopt(
            connection,
            self.hub,
            scope=offer.scope,
            loopback=offer.loopback,
            device_id=offer.device_id,
            device_caps=offer.device_caps,
            agui=offer.agui,
            queue_limit=self.settings.protocol.session_queue_limit,
        )
        record = _ConnectionRecord(
            connection=connection,
            session=adopted,
            owner_id=id(offer.session),
        )
        self._connections[conn_id] = record
        self._session_conn[id(adopted)] = conn_id
        adopted.on_close(lambda: self._forget_connection(conn_id))
        record.task = asyncio.create_task(adopted.run_adopted())

    async def _on_edge_conn_open(self, conn_id: str, payload: dict[str, object]) -> None:
        """Plan 0080 D3: a WebRTC edge peer opens a non-loopback session with DTLS bindings."""
        client_fp = payload.get("client_fp")
        host_fp = payload.get("host_fp")
        if not isinstance(client_fp, str) or not isinstance(host_fp, str):
            with suppress(LinkError):
                await self._send_frame(
                    KIND_CONN_CLOSE,
                    {"conn_id": conn_id, "code": 4001, "reason": "unauthorized"},
                )
            return
        existing = self._connections.pop(conn_id, None)
        if existing is not None:
            with suppress(asyncio.CancelledError, Exception):
                await existing.session.close(1000, "replaced")
        connection = LinkConnection(conn_id, self)
        session = Session(
            connection,
            self.hub,
            token="",
            queue_limit=self.settings.protocol.session_queue_limit,
            loopback=False,
            allowed_hosts=sorted(self.settings.http.merged_allowed_hosts()),
            dtls_fingerprints=(client_fp, host_fp),
        )
        record = _ConnectionRecord(connection=connection, session=session, owner_id=0)
        self._connections[conn_id] = record
        self._session_conn[id(session)] = conn_id
        session.on_close(lambda: self._forget_connection(conn_id))
        record.task = asyncio.create_task(session.run())

    async def _forget_connection(self, conn_id: str) -> None:
        self._connections.pop(conn_id, None)
        for session_id, value in list(self._session_conn.items()):
            if value == conn_id:
                self._session_conn.pop(session_id, None)

    async def _close_conn(self, conn_id: str) -> None:
        record = self._connections.get(conn_id)
        offer = self._offers.pop(conn_id, None)
        if offer is not None and not offer.future.done():
            offer.future.set_exception(LinkUnavailable("link connection closed"))
        self._session_conn = {
            key: value for key, value in self._session_conn.items() if value != conn_id
        }
        self._metrics.pop(conn_id, None)
        if record is None:
            return
        if not record.connection.closed:
            record.connection.feed_close(1000, "closed")
        if record.task is not None and not record.task.done():
            with suppress(asyncio.CancelledError, Exception):
                await record.session.close(1000, "closed")
            if not record.task.done():
                record.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await record.task
        else:
            with suppress(asyncio.CancelledError, Exception):
                await record.session.close(1000, "closed")
        await self._forget_connection(conn_id)


_active: LinkSupervisor | None = None


def set_active(supervisor: LinkSupervisor | None) -> None:
    global _active
    _active = supervisor


def active() -> LinkSupervisor | None:
    return _active


def link_capable() -> bool:
    supervisor = _active
    return supervisor is not None and supervisor.enabled
