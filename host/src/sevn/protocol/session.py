"""Handshake and per-session outbound queue (D5-D7, D12).

A loopback session authenticates with the loopback token or cookie and is the
owner. Any other session (plan 0055 D3) never takes those paths: after ``hello``
it gets a ``challenge`` signed by the host over a fresh nonce and the origin the
client dialled, and must answer with a paired device's signature. Its scope is
that device's scope. ``pair.complete`` is the one other frame such a session may
send before ``auth``.
"""

from __future__ import annotations

import asyncio
import enum
import hmac
import json
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextlib import suppress
from typing import Self, cast
from urllib.parse import urlsplit

from sevn.computer import caps as computer_caps
from sevn.contracts.errors import ProtocolError
from sevn.contracts.events import AGUI_CAP
from sevn.contracts.frames import (
    AuthDevice,
    AuthToken,
    Challenge,
    DeviceCaps,
    DeviceResult,
    FrameError,
    Hello,
    PairComplete,
    Req,
    StreamClose,
    StreamOpen,
    Welcome,
    dump,
    parse,
)
from sevn.control import profile
from sevn.devices import caps as device_caps
from sevn.devices import router as device_router
from sevn.domain.errors import DomainError
from sevn.identity import devices, handshake, pairing
from sevn.log import logger
from sevn.protocol import HOST_CAPS, PROTOCOL_VERSION
from sevn.protocol.agui import event_for_session
from sevn.protocol.errors import (
    CLOSE_SLOW,
    CLOSE_UNAUTHORIZED,
    CLOSE_VERSION,
    REASON_SLOW,
    REASON_UNAUTHORIZED,
    REASON_VERSION,
    Scope,
)
from sevn.protocol.hub import Hub
from sevn.protocol.registry import dispatch, error_res
from sevn.protocol.streams import CHUNK_KIND, Streams, decode_chunk
from sevn.transports.base import BinaryConnection, Connection, ConnectionClosed

_HANDSHAKE_DEADLINE_S = 10.0
_ORIGIN_SCHEMES = frozenset({"ws", "wss"})
_REASON_PAIRED = "paired"
_SIGNATURE_BYTES = 64  # an Ed25519 signature


class _Phase(enum.Enum):
    HELLO = "hello"
    AUTH = "auth"
    READY = "ready"
    # ``paired`` is queued; the session closes once it is sent.
    PAIRED = "paired"


class Session:
    """One protocol session on top of a ``Connection``."""

    scope: Scope
    hub: Hub
    # Plan 0055: whether the transport saw the local machine as the peer (only a
    # loopback session may use the token or cookie), and the paired device a
    # non-loopback session authenticated as.
    loopback: bool
    device_id: str | None

    def __init__(
        self,
        connection: Connection,
        hub: Hub,
        *,
        token: str,
        queue_limit: int,
        cookie: str | None = None,
        loopback: bool = False,
        allowed_hosts: Iterable[str] = (),
        allowed_origins: Iterable[str] = (),
        mcp_callback_url: str | None = None,
        dtls_fingerprints: tuple[str, str] | None = None,
    ) -> None:
        self._connection = connection
        self.hub = hub
        self.scope = "read_only"
        self.loopback = loopback
        self.mcp_callback_url = mcp_callback_url
        self.device_id = None
        self._token = token
        self._queue_limit = queue_limit
        self._phase = _Phase.HELLO
        self._allowed_hosts = frozenset(
            entry.strip().lower() for entry in allowed_hosts if entry.strip()
        )
        self._allowed_origins = frozenset(
            entry.strip().rstrip("/") for entry in allowed_origins if entry.strip()
        )
        self._claimed_device = ""
        # Plan 0085 D2: ``hello.caps`` of a non-loopback session, stored only after device auth.
        self._hello_caps: list[str] = []
        self._device_caps: tuple[str, ...] = ()
        self._origin = ""
        # Plan 0080 D3: (client_fp, host_fp) from the DTLS stack for WebRTC edge sessions.
        self._dtls_fps = dtls_fingerprints
        self._nonce = b""
        # Set when ``hello.origin`` is missing or not allowed: every answer is refused.
        self._origin_refused = False
        self._cookie_ok = False
        self._cookie_rejected = False
        # A non-loopback session never looks at the cookie (D4).
        if cookie is not None and loopback:
            if _same(cookie, token):
                self._cookie_ok = True
            else:
                self._cookie_rejected = True
        self._pending: deque[str | bytes] = deque()
        self.streams = Streams()
        self._deferred: list[str] = []
        self._agui = False
        self._held: list[str] = []
        self._hold_live = False
        self._replaying = False
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._in_request = False
        self._closing = False
        self._closed = False
        self._attached = False
        self._flushed = asyncio.Event()
        self._close_hooks: list[Callable[[], Awaitable[None]]] = []

    @classmethod
    def for_test(
        cls,
        *,
        scope: Scope,
        loopback: bool = True,
        hub: Hub | None = None,
        device_id: str | None = None,
    ) -> Self:
        session = cls.__new__(cls)
        session.scope = scope
        session.loopback = loopback
        session.mcp_callback_url = None
        session.device_id = device_id
        if hub is not None:
            session.hub = hub
        session._pending = deque()
        session.streams = Streams()
        session._wake = asyncio.Event()
        session._flushed = asyncio.Event()
        session._queue_limit = 0
        session._closing = False
        session._closed = False
        session._attached = False
        session._close_hooks = []
        session._dtls_fps = None
        session._allowed_origins = frozenset[str]()
        return session

    @classmethod
    def adopt(
        cls,
        connection: Connection,
        hub: Hub,
        *,
        scope: Scope,
        loopback: bool = False,
        device_id: str | None = None,
        device_caps: tuple[str, ...] = (),
        agui: bool = False,
        queue_limit: int = 1000,
    ) -> Self:
        """A ready session for a transport that already authenticated the peer (0065 D4)."""
        session = cls(connection, hub, token="", queue_limit=queue_limit, loopback=loopback)
        session.scope = scope
        session.device_id = device_id
        session._phase = _Phase.READY
        session._agui = agui
        session._device_caps = device_caps
        if not loopback and device_id is not None:
            hub.bind_device(device_id, session)
        return session

    async def run_adopted(self) -> None:
        """Run an adopted ready session: no handshake, no welcome (0065 D4)."""
        await self.hub.attach(self)
        self._attached = True
        sender = asyncio.create_task(self._send_loop())
        try:
            await self._receive_loop()
        finally:
            sender.cancel()
            with suppress(asyncio.CancelledError, ConnectionClosed):
                await sender
            if not self._closed:
                with suppress(Exception):
                    await self.close(1000, "closed")

    @property
    def closed(self) -> bool:
        return self._closed

    def on_close(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Run ``hook`` once when this session starts closing."""
        if not self.closed:
            self._close_hooks.append(hook)

    async def run(self) -> None:
        sender = asyncio.create_task(self._send_loop())
        deadline = asyncio.create_task(self._handshake_deadline())
        try:
            await self._receive_loop()
        finally:
            deadline.cancel()
            sender.cancel()
            with suppress(asyncio.CancelledError, ConnectionClosed):
                await sender
            with suppress(asyncio.CancelledError):
                await deadline
            if not self._closed:
                with suppress(Exception):
                    await self.close(1000, "closed")

    async def _handshake_deadline(self) -> None:
        await asyncio.sleep(_HANDSHAKE_DEADLINE_S)
        if self._phase is not _Phase.READY and not self._closed:
            await self.close(1002, "handshake timeout")

    async def close(self, code: int, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True
        self._pending.clear()
        self.streams.clear()
        self._wake.set()
        self._flushed.set()
        attached = self._attached
        self._attached = False
        if self.device_id is not None:
            self.hub.unbind_device(self.device_id, self)
            device_router.drop(self)
        hooks = list(self._close_hooks)
        self._close_hooks.clear()
        if hooks:
            results = await asyncio.gather(*(hook() for hook in hooks), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    logger.error("session close hook failed: {error}", error=type(result).__name__)
        await self._connection.close(code, reason)
        if attached:
            await self.hub.detach(self)

    def deliver(self, frame: str) -> None:
        if self._closing or self._phase is not _Phase.READY:
            return
        if self._hold_live and not self._replaying:
            self._held.append(frame)
            return
        presented = event_for_session(frame, agui=self._agui)
        if presented is None:
            return
        if self._in_request:
            self._deferred.append(presented)
            return
        self.enqueue(presented)

    def hold_live(self) -> None:
        self._hold_live = True

    def replay(self, frame: str) -> None:
        self._replaying = True
        try:
            self.deliver(frame)
        finally:
            self._replaying = False

    def release_live(self, high_water: int) -> None:
        self._hold_live = False
        held = self._held
        self._held = []
        for frame in held:
            seq = _evt_seq(frame)
            if seq is not None and seq <= high_water:
                continue
            self.deliver(frame)

    def enqueue(self, text: str | bytes) -> None:
        if self._closing:
            return
        if len(self._pending) >= self._queue_limit:
            self._closing = True
            self._spawn(self.close(CLOSE_SLOW, REASON_SLOW))
            return
        self._pending.append(text)
        self._wake.set()

    @property
    def supports_streams(self) -> bool:
        return isinstance(self._connection, BinaryConnection)

    async def send_stream_frame(self, frame: str | bytes) -> None:
        if not self.supports_streams:
            raise ProtocolError(
                "voice_unavailable", "binary streams are unavailable", {"reason": "engine_error"}
            )
        while len(self._pending) >= self._queue_limit and not self._closing:
            self._flushed.clear()
            await self._flushed.wait()
        if self._closing:
            raise ConnectionClosed(1000, "closed")
        self.enqueue(frame)

    async def _on_binary(self, raw: bytes) -> None:
        if self._phase is not _Phase.READY or not raw or raw[0] != CHUNK_KIND:
            await self.close(1002, "protocol error")
            return
        if self.scope != "owner":
            return
        decoded = decode_chunk(raw)
        if decoded is not None:
            stream_id, payload = decoded
            if not self.streams.append(stream_id, payload):
                self.enqueue(
                    dump(StreamClose(t="stream.close", stream_id=stream_id, reason="too_large"))
                )

    async def _receive_loop(self) -> None:
        while not self._closed:
            try:
                conn = self._connection
                raw = (
                    await conn.recv_frame()
                    if isinstance(conn, BinaryConnection)
                    else await conn.recv_text()
                )
            except ConnectionClosed:
                return
            if isinstance(raw, bytes):
                await self._on_binary(raw)
                continue
            try:
                frame = parse(raw)
            except FrameError:
                await self.close(1002, "protocol error")
                return
            await self._on_frame(frame)

    async def _on_frame(self, frame: object) -> None:
        if self._phase is _Phase.PAIRED:
            return
        if isinstance(frame, Hello) and self._phase is _Phase.HELLO:
            await self._on_hello(frame)
            return
        if not self.loopback and self._phase is _Phase.AUTH:
            if isinstance(frame, AuthDevice):
                await self._on_device_auth(frame.device_sig)
                return
            if isinstance(frame, PairComplete):
                await self._on_pair_complete(frame)
                return
            if isinstance(frame, AuthToken):
                await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
                return
        if isinstance(frame, AuthToken) and self._phase is _Phase.AUTH:
            await self._on_auth(frame.token)
            return
        if isinstance(frame, AuthDevice) and self._phase is _Phase.AUTH:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        if isinstance(frame, Req):
            if self._phase is not _Phase.READY:
                self.enqueue(
                    dump(error_res(frame.id, ProtocolError("protocol_error", "not authenticated")))
                )
                return
            await self._on_req(frame)
            return
        if self._phase is not _Phase.READY:
            await self.close(1002, "protocol error")
            return
        if isinstance(frame, StreamOpen) and self.supports_streams and self.scope == "owner":
            if not self.streams.open(frame.stream_id, frame.kind, frame.meta):
                self.enqueue(
                    dump(
                        StreamClose(
                            t="stream.close", stream_id=frame.stream_id, reason="stream_limit"
                        )
                    )
                )
        elif isinstance(frame, StreamClose) and self.scope == "owner":
            self.streams.close(frame.stream_id, frame.reason)
        elif isinstance(frame, DeviceCaps):
            await self._on_device_caps(frame)
        elif isinstance(frame, DeviceResult) and not self.loopback and self.device_id is not None:
            device_router.resolve(self, frame)

    async def _on_hello(self, hello: Hello) -> None:
        if not _compatible(hello.proto):
            await self.close(CLOSE_VERSION, REASON_VERSION)
            return
        self._agui = AGUI_CAP in hello.caps
        if not self.loopback:
            await self._challenge(hello)
            return
        if self._cookie_rejected:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        if self._cookie_ok:
            await self._enter_ready()
            return
        self._phase = _Phase.AUTH

    async def _on_auth(self, token: str) -> None:
        if not _same(token, self._token):
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        await self._enter_ready()

    async def _challenge(self, hello: Hello) -> None:
        """D3: sign a fresh nonce and the transport binding; the device answers next."""
        if self._dtls_fps is not None:
            nonce = handshake.new_nonce()
            if len(nonce) != handshake.NONCE_BYTES or not self.hub.claim_nonce(nonce):
                logger.warning("handshake nonce reused; refusing the session")
                await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
                return
            self._claimed_device = hello.device
            self._hello_caps = list(hello.caps)
            self._nonce = nonce
            client_fp, host_fp = self._dtls_fps
            identity = self.hub.identity
            message = handshake.dtls_challenge_message(nonce, client_fp, host_fp)
            challenge = Challenge(
                t="challenge",
                nonce=handshake.b64u(nonce),
                host=identity.host_id,
                host_sig=handshake.b64u(identity.sign(message)),
            )
            self._phase = _Phase.AUTH
            self.enqueue(dump(challenge))
            return
        origin = hello.origin
        if origin is None or not _origin_allowed(
            origin, self._allowed_hosts, self._allowed_origins
        ):
            # Every non-loopback session gets a challenge (plan 0055 D4), but the host signs
            # nothing for an origin it does not serve: the signature is random bytes, and the
            # answer, whatever it is, closes with 4001.
            self._origin_refused = True
            self._phase = _Phase.AUTH
            decoy = Challenge(
                t="challenge",
                nonce=handshake.b64u(secrets.token_bytes(handshake.NONCE_BYTES)),
                host=self.hub.identity.host_id,
                host_sig=handshake.b64u(secrets.token_bytes(_SIGNATURE_BYTES)),
            )
            self.enqueue(dump(decoy))
            return
        nonce = handshake.new_nonce()
        if len(nonce) != handshake.NONCE_BYTES or not self.hub.claim_nonce(nonce):
            logger.warning("handshake nonce reused; refusing the session")
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        self._claimed_device = hello.device
        self._hello_caps = list(hello.caps)
        self._origin = origin
        self._nonce = nonce
        identity = self.hub.identity
        challenge = Challenge(
            t="challenge",
            nonce=handshake.b64u(nonce),
            host=identity.host_id,
            host_sig=handshake.b64u(identity.sign(handshake.challenge_message(nonce, origin))),
        )
        self._phase = _Phase.AUTH
        self.enqueue(dump(challenge))

    async def _on_device_auth(self, device_sig: str) -> None:
        if self._origin_refused:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        device_id = self._claimed_device
        device = await devices.live_device(device_id) if device_id else None
        if device is None:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        try:
            if self._dtls_fps is not None:
                client_fp, host_fp = self._dtls_fps
                handshake.verify_dtls_auth(
                    device.pubkey_ed25519,
                    self._nonce,
                    host_fp,
                    client_fp,
                    device_sig,
                )
            else:
                handshake.verify_auth(
                    device.pubkey_ed25519,
                    self._nonce,
                    self._origin,
                    self.hub.identity.host_pubkey_fp,
                    device_sig,
                )
        except handshake.BadSignature:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        # Bind before the revocation re-check: a revoke that commits after
        # ``advertise`` finds this session in the hub and closes it.
        self.device_id = device_id
        self.hub.bind_device(device_id, self)
        # ``advertise`` sets ``last_seen`` and, plan 0085 D2, stores ``hello.caps`` only now
        # that the device proved its key; ``None`` means it was revoked meanwhile.
        kept = await device_caps.advertise(device_id, self._hello_caps)
        if kept is None:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        self._device_caps = tuple(kept)
        self.scope = device.scope
        await self._enter_ready()

    async def _on_device_caps(self, frame: DeviceCaps) -> None:
        """D2: a paired device replaces what it offers. Loopback sessions have no device."""
        device_id = self.device_id
        if self.loopback or device_id is None:
            return
        kept = await device_caps.advertise(device_id, frame.caps)
        if kept is None:
            # Revoked meanwhile: the revoke closes this session too; never keep it open.
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        self._device_caps = tuple(kept)

    @property
    def device_caps(self) -> tuple[str, ...]:
        """Plan 0085 D2: what this device session last advertised (none before auth)."""
        return self._device_caps

    def send_device_frame(self, frame: str) -> bool:
        """Plan 0085 D4, D11d: queue one ``device.call`` or ``device.cancel``.

        ``False`` when this session cannot take it.
        """
        if self._closing or self._phase is not _Phase.READY or self.device_id is None:
            return False
        self.enqueue(frame)
        return not self._closing

    async def _on_pair_complete(self, frame: PairComplete) -> None:
        """D1: store the device, send ``paired``, close; the device reconnects."""
        if self._origin_refused:
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        try:
            paired = await pairing.complete(frame, identity=self.hub.identity)
        except (ProtocolError, ValueError):
            await self.close(CLOSE_UNAUTHORIZED, REASON_UNAUTHORIZED)
            return
        self._phase = _Phase.PAIRED
        self.enqueue(dump(paired))
        while self._pending and not self._closed:
            self._flushed.clear()
            await self._flushed.wait()
        await self.close(1000, _REASON_PAIRED)

    async def _enter_ready(self) -> None:
        if self.loopback:
            self.scope = "owner"
        self._phase = _Phase.READY
        host_seq = await self.hub.host_seq()
        try:
            level = (await asyncio.to_thread(profile.effective)).profile.level
        except DomainError:
            level = "restricted"
        computer = await asyncio.to_thread(computer_caps.host_caps)
        if self._closed:
            # Revoked while authenticating: never attach a closed session.
            return
        await self.hub.attach(self)
        self._attached = True
        link_caps: list[str] = []
        if self.scope == "owner":
            from sevn.transports import link as link_transport

            if link_transport.link_capable():
                link_caps = ["link"]
        welcome = Welcome(
            t="welcome",
            proto=PROTOCOL_VERSION,
            host_seq=host_seq,
            caps=[
                *HOST_CAPS,
                *(["stream"] if self.supports_streams else []),
                f"control:{level}",
                *computer,
                *link_caps,
            ],
        )
        self.enqueue(dump(welcome))

    async def _on_req(self, req: Req) -> None:
        self._in_request = True
        try:
            res = await dispatch(self, req)
        finally:
            self._in_request = False
            pending = self._deferred
            self._deferred = []
        self.enqueue(dump(res))
        for frame in pending:
            self.enqueue(frame)

    async def _send_loop(self) -> None:
        while True:
            if not self._pending:
                if self._closing:
                    return
                self._wake.clear()
                if not self._pending:
                    await self._wake.wait()
                    continue
            if self._closing:
                return
            text = self._pending[0]
            try:
                conn = self._connection
                if isinstance(text, bytes):
                    if not isinstance(conn, BinaryConnection):
                        return
                    await conn.send_bytes(text)
                else:
                    await conn.send_text(text)
            except ConnectionClosed:
                return
            if self._pending and self._pending[0] == text:
                self._pending.popleft()
            if not self._pending:
                self._flushed.set()

    def _spawn(self, coro: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.opt(exception=exc).error("session task failed")

        task.add_done_callback(_done)


def _evt_seq(frame: str) -> int | None:
    try:
        parsed: object = json.loads(frame)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    body = cast("dict[str, object]", parsed)
    if body.get("t") != "evt":
        return None
    seq = body.get("s")
    if isinstance(seq, int) and not isinstance(seq, bool):
        return seq
    return None


def _compatible(proto: list[int]) -> bool:
    low, high = proto
    if low > high:
        return False
    return low <= PROTOCOL_VERSION <= high


def _origin_allowed(
    origin: str,
    allowed_hosts: frozenset[str],
    allowed_origins: frozenset[str] = frozenset(),
) -> bool:
    """D3: a bare ``ws``/``wss`` origin whose host (and port, if any) is an allowed host,
    or an exact ``http.allowed_origins`` entry (a SPA served from another host).
    """
    if origin.strip().rstrip("/") in allowed_origins:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in _ORIGIN_SCHEMES or "@" in parts.netloc or parts.netloc == "":
        return False
    if origin != f"{parts.scheme}://{parts.netloc}":
        return False
    return parts.netloc.lower() in allowed_hosts


def _same(left: str, right: str) -> bool:
    left_b = left.encode()
    right_b = right.encode()
    if len(left_b) != len(right_b):
        return False
    return hmac.compare_digest(left_b, right_b)
