"""Device-capability helpers (plan 0085 D2-D5).

A paired device connects over a real non-loopback memory session, passes the D3
handshake with ``hello.caps`` set, and answers ``device.call`` frames the way a
client app would. Product imports stay inside functions, so collection works
before W2 / W3 exist.

Pinned wire shapes this module drives (see the 0085 test plan):
- ``{"t": "device.caps", "caps": [...]}`` (client -> host, after ``welcome``);
- ``{"t": "device.call", "call_id", "cap", "action", "args", "bot_id", "turn_id"}``
  (host -> client);
- ``{"t": "device.result", "call_id", "ok", "data"?, "attachment_ids"?, "error"?}``
  (client -> host); a refusal's ``error`` is ``{"code": "device_refused", "message": <reason>,
  "data": {"reason": <reason>}}``;
- ``{"t": "device.cancel", "call_id"}`` (host -> client, D11d): the host stopped waiting.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from support.memory import MemoryHost, recv_frame, send_frame
from support.pairing import (
    ORIGIN,
    Device,
    sign_auth,
    unb64u,
    verify_host_sig,
)

# D1: every capability and its actions, as tool names ``device.<cap>.<action>``.
ACTIONS: dict[str, tuple[str, ...]] = {
    "device.camera": ("photo", "clip"),
    "device.location": ("get",),
    "device.notify": ("send",),
    "device.screen": ("capture",),
    "device.files": ("pick", "read"),
    "device.shell": ("run",),
    "device.contacts": ("search",),
    "device.calendar": ("list",),
}
REASONS: tuple[str, ...] = ("os_permission_denied", "capability_off", "user_denied", "not_visible")


def tool_names(cap: str) -> set[str]:
    return {f"{cap}.{action}" for action in ACTIONS[cap]}


def hello_frame(device_id: str, caps: list[str], *, origin: str = ORIGIN) -> dict[str, Any]:
    return {
        "t": "hello",
        "proto": [1, 1],
        "client": "web",
        "device": device_id,
        "last_seq": 0,
        "caps": caps,
        "origin": origin,
    }


async def connect_device(
    host: MemoryHost,
    device: Device,
    *,
    caps: list[str],
    origin: str = ORIGIN,
) -> Any:
    """Open a remote session, pass the D3 handshake with ``hello.caps``; return the client."""
    client, _session = host.open_remote()
    await send_frame(client, hello_frame(device.id, caps, origin=origin))
    challenge = await recv_frame(client)
    assert challenge["t"] == "challenge", challenge
    nonce = unb64u(challenge["nonce"])
    identity = host.hub.identity
    verify_host_sig(identity.public_key, nonce, origin, challenge["host_sig"])
    signature = sign_auth(device.key, nonce, origin, identity.host_pubkey_fp)
    await send_frame(client, {"t": "auth", "device_sig": signature})
    welcome = await recv_frame(client)
    assert welcome["t"] == "welcome", welcome
    return client


async def next_device_call(client: Any, seconds: float = 2.0) -> dict[str, Any]:
    """The next ``device.call`` frame; ``evt`` / ``tick`` / ``res`` frames are skipped."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("no device.call frame arrived")
        frame = await recv_frame(client, remaining)
        if frame.get("t") == "device.call":
            return frame


async def assert_no_device_call(client: Any, seconds: float = 0.3) -> None:
    """Fail when a ``device.call`` frame arrives within ``seconds``."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        try:
            frame = await recv_frame(client, remaining)
        except TimeoutError:
            return
        assert frame.get("t") != "device.call", frame


def result_frame(
    call_id: str,
    *,
    ok: bool = True,
    data: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    frame: dict[str, Any] = {"t": "device.result", "call_id": call_id, "ok": ok}
    if data is not None:
        frame["data"] = data
    if attachment_ids is not None:
        frame["attachment_ids"] = attachment_ids
    if error is not None:
        frame["error"] = error
    return frame


def refusal(reason: str) -> dict[str, Any]:
    """D4 refusal body a client sends with ``ok: false``."""
    return {"code": "device_refused", "message": reason, "data": {"reason": reason}}


async def send_result(client: Any, call_id: str, **kwargs: Any) -> None:
    await send_frame(client, result_frame(call_id, **kwargs))


type Responder = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


async def answer_ok(_call: dict[str, Any]) -> dict[str, Any] | None:
    return {"ok": True, "data": {}}


@dataclass
class FakeDevice:
    """Serves ``device.call`` frames on one client until stopped.

    ``respond`` maps a call to ``result_frame`` keyword arguments, or ``None`` for
    a device that never answers.
    """

    client: Any
    respond: Responder = answer_ok
    calls: list[dict[str, Any]] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None

    def start(self) -> FakeDevice:
        self._task = asyncio.create_task(self._serve())
        return self

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._task

    async def wait_call(self, seconds: float = 5.0) -> dict[str, Any]:
        await asyncio.wait_for(self.arrived.wait(), seconds)
        return self.calls[-1]

    async def wait_cancel(self, seconds: float = 2.0) -> str:
        """The latest ``device.cancel`` call id (plan 0085 D11d)."""
        try:
            await asyncio.wait_for(self.cancelled.wait(), seconds)
        except TimeoutError:
            raise AssertionError("no device.cancel frame arrived") from None
        return self.cancels[-1]

    async def _serve(self) -> None:
        from sevn.transports.base import ConnectionClosed

        while True:
            try:
                frame = await recv_frame(self.client, 3600)
            except (ConnectionClosed, TimeoutError):
                return
            if frame.get("t") == "device.cancel":
                self.cancels.append(frame["call_id"])
                self.cancelled.set()
                continue
            if frame.get("t") != "device.call":
                continue
            self.calls.append(frame)
            self.arrived.set()
            reply = await self.respond(frame)
            if reply is not None:
                await send_result(self.client, frame["call_id"], **reply)


def device_caps(home: Path, device_id: str) -> list[str] | None:
    """``devices.caps`` for one row, decoded; ``None`` when the column is NULL."""
    with sqlite3.connect(home / "sevn.db") as connection:
        row = connection.execute("SELECT caps FROM devices WHERE id = ?", (device_id,)).fetchone()
    assert row is not None, device_id
    raw = row[0]
    if raw is None:
        return None
    decoded = json.loads(raw) if isinstance(raw, str) else raw
    assert isinstance(decoded, list), raw
    return [str(item) for item in decoded]


def stored_caps(home: Path, device_id: str) -> list[str]:
    """Like ``device_caps`` but a NULL column reads as no capabilities."""
    return device_caps(home, device_id) or []


async def wait_caps(
    home: Path, device_id: str, expected: set[str], *, seconds: float = 2.0
) -> list[str]:
    """Poll ``devices.caps`` until it holds exactly ``expected``."""
    deadline = asyncio.get_running_loop().time() + seconds
    seen: list[str] = []
    while asyncio.get_running_loop().time() < deadline:
        seen = stored_caps(home, device_id)
        if set(seen) == expected:
            return seen
        await asyncio.sleep(0.02)
    raise AssertionError(f"devices.caps for {device_id} is {seen}, expected {sorted(expected)}")


def audit_rows(home: Path, action: str | None = None) -> list[dict[str, Any]]:
    """``audit_log`` rows (oldest first), ``detail`` decoded."""
    sql = "SELECT actor, device_id, bot_id, action, detail, outcome FROM audit_log"
    args: tuple[object, ...] = ()
    if action is not None:
        sql += " WHERE action = ?"
        args = (action,)
    with sqlite3.connect(home / "sevn.db") as connection:
        connection.row_factory = sqlite3.Row
        rows = list(connection.execute(sql + " ORDER BY id", args))
    found: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        detail = item["detail"]
        item["detail"] = json.loads(detail) if isinstance(detail, str) else detail
        found.append(item)
    return found
