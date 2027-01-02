"""Durable fan-out, tick coalescing, and sync.since replay (D10, D12)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol, cast

from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.contracts.errors import JsonObject, JsonValue, ProtocolError
from sevn.contracts.frames import Evt, Tick, dump
from sevn.identity import HostIdentity, load_or_create
from sevn.log import logger
from sevn.paths import Paths
from sevn.protocol.errors import CLOSE_REVOKED, REASON_REVOKED
from sevn.protocol.ticks import Clock, TickCoalescer
from sevn.secrets.backends import open_backend
from sevn.store.db import utcnow
from sevn.store.models import Event, OpLogEntry
from sevn.store.oplog import OpLog
from sevn.store.outbox import Outbox

type OpWork = Callable[[], Awaitable[Mapping[str, object]]]

_OP_SEP = "\x1f"
# D3: a handshake nonce is never accepted twice within this window.
_NONCE_WINDOW_S = 600.0
_active_op: ContextVar[tuple[str, str, asyncio.Task[object] | None] | None] = ContextVar(
    "sevn_active_op", default=None
)


def _current_op() -> tuple[str, str] | None:
    active = _active_op.get()
    # Background tasks inherit context variables but do not own the request.
    if active is not None and active[2] is asyncio.current_task():
        return active[0], active[1]
    return None


class Peer(Protocol):
    def deliver(self, frame: str) -> None: ...

    def hold_live(self) -> None: ...

    def replay(self, frame: str) -> None: ...

    def release_live(self, high_water: int) -> None: ...


class DevicePeer(Protocol):
    """A session authenticated as a paired device; the hub can cut it off."""

    async def close(self, code: int, reason: str) -> None: ...

    # Plan 0085 D2, D4: what this session offers, and sending it a ``device.*`` frame.
    @property
    def device_caps(self) -> tuple[str, ...]: ...

    def send_device_frame(self, frame: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class SyncPage:
    host_seq: int
    next_seq: int
    more: bool


class Hub:
    """Appends durable events and fans frames out to ready sessions.

    The peer set lock is never held across a send. Sessions enqueue without
    waiting for the client to read.
    """

    def __init__(self, outbox: Outbox, oplog: OpLog, *, clock: Clock | None = None) -> None:
        self.outbox = outbox
        self.oplog = oplog
        self.identity = _load_identity()
        self._lock = asyncio.Lock()
        self._op_locks: dict[str, asyncio.Lock] = {}
        self._peers: dict[int, Peer] = {}
        self._device_peers: dict[str, dict[int, DevicePeer]] = {}
        self._nonces: dict[bytes, float] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._ticks = TickCoalescer(self._on_tick, clock)

    async def attach(self, peer: Peer) -> None:
        async with self._lock:
            self._peers[id(peer)] = peer

    async def detach(self, peer: Peer) -> None:
        async with self._lock:
            self._peers.pop(id(peer), None)

    def claim_nonce(self, nonce: bytes) -> bool:
        """Record a handshake nonce. ``False`` when it was issued in the last 10 minutes."""
        now = time.monotonic()
        # Insertion order is issue order, so expired entries sit at the front.
        while self._nonces:
            oldest, issued = next(iter(self._nonces.items()))
            if now - issued < _NONCE_WINDOW_S:
                break
            del self._nonces[oldest]
        if nonce in self._nonces:
            return False
        self._nonces[nonce] = now
        return True

    def bind_device(self, device_id: str, peer: DevicePeer) -> None:
        self._device_peers.setdefault(device_id, {})[id(peer)] = peer

    def unbind_device(self, device_id: str, peer: DevicePeer) -> None:
        peers = self._device_peers.get(device_id)
        if peers is None:
            return
        peers.pop(id(peer), None)
        if not peers:
            del self._device_peers[device_id]

    def device_peers(self, device_id: str) -> list[DevicePeer]:
        """Live sessions of one device, newest first (plan 0085 D4)."""
        return list(reversed(self._device_peers.get(device_id, {}).values()))

    def online_device_ids(self) -> list[str]:
        """Devices with at least one live session, in the order they first connected."""
        return list(self._device_peers)

    async def close_device(self, device_id: str) -> None:
        """Close every live session of a revoked device with 4003 ``revoked`` (D2)."""
        peers = self._device_peers.pop(device_id, {})
        if not peers:
            return
        results = await asyncio.gather(
            *(peer.close(CLOSE_REVOKED, REASON_REVOKED) for peer in peers.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.opt(exception=result).error("closing a revoked device session failed")
        logger.info("closed {} session(s) of revoked device {}", len(peers), device_id)

    async def emit(self, type: str, entity: str, payload: Mapping[str, object]) -> Event:
        event = await self.outbox.append(type, entity, payload, op=_current_op())
        await self._fanout(_event_frame(event))
        await self._notify_event(event)
        return event

    def stage_op_result(self, session: AsyncSession, result: Mapping[str, object]) -> None:
        """Save the current request's replay result in its domain transaction."""
        op = _current_op()
        if op is not None:
            op_id, method = op
            session.add(
                OpLogEntry(op_id=op_id, method=method, result=dict(result), created_at=utcnow())
            )

    async def relay(self, event: Event) -> None:
        """Fan out an event that was already committed with the turn."""
        await self._fanout(_event_frame(event))
        await self._notify_event(event)

    async def _notify_event(self, event: Event) -> None:
        if event.type in {"turn.started", "turn.waiting", "turn.finished", "agent.updated"}:
            from sevn.notify import schedule_live_activity_update

            await schedule_live_activity_update(self, event.type)

    def tick(self, kind: str, key: str, data: Mapping[str, object]) -> None:
        self._ticks.add(kind, key, _as_json_object(data))

    async def tick_now(self, kind: str, data: Mapping[str, object]) -> None:
        await self._fanout(dump(Tick(t="tick", k=kind, d=_as_json_object(data))))

    async def flush_tick(self, kind: str, key: str) -> None:
        payload = self._ticks.pop(kind, key)
        if payload is not None:
            await self.tick_now(kind, payload)

    async def sync_since(self, peer: Peer, seq: int, *, limit: int) -> SyncPage:
        """Replay one page. Live frames at or below the page stay out of the mix."""
        peer.hold_live()
        high = seq
        try:
            head = await self.outbox.head()
            high = head
            if seq > head:
                return SyncPage(host_seq=head, next_seq=head, more=False)
            rows = await self.outbox.since(seq, limit=limit + 1)
            more = len(rows) > limit
            page = rows[:limit]
            for row in page:
                peer.replay(_event_frame(row))
            if page:
                high = page[-1].seq
            next_seq = head if not more else high
            return SyncPage(host_seq=head, next_seq=next_seq, more=more)
        finally:
            peer.release_live(high)

    async def host_seq(self) -> int:
        return await self.outbox.head()

    async def claim_op(
        self,
        op_id: str,
        method: str,
        params_hash: str,
        work: OpWork,
        *,
        stored: Callable[[dict[str, object]], dict[str, object]] | None = None,
        replay: OpWork | None = None,
    ) -> dict[str, object]:
        """Run ``work`` once per ``op_id`` and replay the stored result after that.

        ``stored`` maps the result to what the op log keeps, so a value shown
        only once (a share link's secret) never reaches the database.
        """
        stored_method = f"{method}{_OP_SEP}{params_hash}" if params_hash else method
        async with self._lock_for(op_id):
            found = await self.oplog.lookup(op_id)
            if found is not None:
                _require_same_op(found.method, stored_method)
                if found.result.get("_pending") is True:
                    raise ProtocolError("op_in_progress", "op is still running")
                return dict(await replay()) if replay is not None else dict(found.result)
            token = _active_op.set((op_id, stored_method, asyncio.current_task()))
            try:
                result = dict(await work())
            except Exception:
                # A failed op must not stay "in progress": the caller could
                # never retry it under the same op_id until retention ends.
                await self.oplog.forget_pending(op_id)
                raise
            finally:
                _active_op.reset(token)
            kept = stored(result) if stored is not None else result
            saved = await self.oplog.lookup(op_id)
            if saved is None:
                await self.oplog.record(op_id, stored_method, kept)
            elif saved.result.get("_pending") is True:
                await self.oplog.replace_result(op_id, kept)
            return result

    def _lock_for(self, op_id: str) -> asyncio.Lock:
        lock = self._op_locks.get(op_id)
        if lock is None:
            lock = asyncio.Lock()
            self._op_locks[op_id] = lock
        return lock

    async def _fanout(self, frame: str) -> None:
        async with self._lock:
            peers = tuple(self._peers.values())
        for peer in peers:
            peer.deliver(frame)

    def _on_tick(self, kind: str, data: dict[str, JsonValue]) -> None:
        frame = dump(Tick(t="tick", k=kind, d=data))
        self._later(self._fanout(frame))

    def _later(self, coro: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)

        def _done(done: asyncio.Task[None]) -> None:
            self._background.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.opt(exception=exc).error("hub task failed")

        task.add_done_callback(_done)


def _require_same_op(stored: str, expected: str) -> None:
    stored_method, _, stored_hash = stored.partition(_OP_SEP)
    expected_method, _, expected_hash = expected.partition(_OP_SEP)
    if stored_method != expected_method or (stored_hash != "" and stored_hash != expected_hash):
        raise ProtocolError("op_mismatch", "op_id does not match the original call")


def _load_identity() -> HostIdentity:
    return load_or_create(open_backend(Settings.load(), Paths.from_env()))


def _event_frame(event: Event) -> str:
    return dump(Evt(t="evt", s=event.seq, k=event.type, d=_as_json_object(event.payload)))


def _as_json_object(data: Mapping[str, object]) -> JsonObject:
    body: dict[str, JsonValue] = {}
    for key, value in data.items():
        body[key] = _json_value(value)
    return body


def _json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        raw = cast("Mapping[object, object]", value)
        nested: dict[str, JsonValue] = {}
        for key, item in raw.items():
            nested[str(key)] = _json_value(item)
        return nested
    if isinstance(value, list):
        items = cast("list[object]", value)
        return [_json_value(item) for item in items]
    raise TypeError("event payload is not JSON")
