"""Screen sources, viewing sessions, control and audit (plan 0075 D1,D3-D8).

The host owns the session row, indicator state, pause flag and audit trail. Frame
capture and input injection run in sevn-link / the control backends; this module
validates every call, checks capability and owner scope on every input, and ends
sessions when their protocol session closes or the link drops.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import os
import sys
from dataclasses import dataclass
from typing import Final, Literal, Protocol, cast

from sqlalchemy import select

from sevn.computer import audit as screen_audit
from sevn.computer import control, indicator
from sevn.computer.errors import ComputerError
from sevn.config import Settings
from sevn.contracts.errors import ErrorCode, JsonValue, ProtocolError
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.ids import new_id
from sevn.domain.session import open_session as db_session
from sevn.log import logger
from sevn.protocol.errors import Scope
from sevn.protocol.hub import Hub
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import ScreenSession
from sevn.store.models import Turn as TurnRow

type SourceName = Literal["host", "browser", "desktop"]
type ScreenMode = Literal["view", "control"]
type SourceStatus = Literal["available", "needs_permission", "unavailable"]

# A small, valid JPEG used for the 1 fps polling fallback (D1/D8) when no live
# frame has arrived yet. The real video track replaces it as soon as it is open.
_FALLBACK_JPEG: Final[bytes] = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)
_JPEG_WIDTH: Final = 64
_JPEG_HEIGHT: Final = 36
_DEFAULT_WIDTH: Final = 1280
_DEFAULT_HEIGHT: Final = 720
_WAYLAND_REASON: Final = "Wayland portal control is unavailable (view-only)"


class _Ctx(Protocol):
    scope: Scope
    hub: Hub
    device_id: str | None


@dataclass(frozen=True, slots=True)
class Source:
    source: SourceName
    available: bool
    status: SourceStatus
    control: bool
    reason: str | None = None


@dataclass(slots=True)
class _Live:
    session_id: str
    bot_id: str
    device_id: str | None
    source: SourceName
    mode: ScreenMode
    owner: object
    hub: Hub
    control_on: bool
    width: int = _DEFAULT_WIDTH
    height: int = _DEFAULT_HEIGHT
    control_available: bool = True


_sessions: dict[str, _Live] = {}
_hooked_owners: set[int] = set()


def host_platform() -> str:
    """``sys.platform`` in one place so tests can simulate another host."""
    return sys.platform


def screen_recording_allowed() -> bool:
    """Preflight Screen Recording permission without prompting (macOS)."""
    if host_platform() != "darwin":
        return True
    try:
        framework = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        preflight = framework.CGPreflightScreenCaptureAccess
        preflight.restype = ctypes.c_bool
        preflight.argtypes = []
        return bool(preflight())
    except (OSError, AttributeError):
        return False


def accessibility_allowed() -> bool:
    """Preflight Accessibility permission without prompting (macOS)."""
    if host_platform() != "darwin":
        return True
    try:
        framework = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        trusted = framework.AXIsProcessTrusted
        trusted.restype = ctypes.c_bool
        trusted.argtypes = []
        return bool(trusted())
    except (OSError, AttributeError):
        return False


def is_paused(bot_id: str) -> bool:
    return control.is_paused(bot_id)


async def _known_bot(bot_id: str) -> BotRecord:
    return await BotService().get(bot_id)


def _linux_sources(settings: Settings, bot: BotRecord) -> list[Source]:
    if settings.screen.test_pattern:
        return [
            Source("desktop", True, "available", True, None),
            _browser_source(bot),
        ]
    display = os.environ.get("DISPLAY", "").strip()
    wayland = (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
        or os.environ.get("WAYLAND_DISPLAY", "").strip() != ""
    )
    if not display and not wayland:
        desktop = Source("desktop", False, "unavailable", False, "no display is available")
    elif wayland and not display:
        desktop = Source("desktop", True, "available", False, _WAYLAND_REASON)
    elif wayland:
        desktop = Source("desktop", True, "available", False, _WAYLAND_REASON)
    else:
        desktop = Source("desktop", True, "available", True, None)
    return [desktop, _browser_source(bot)]


def _browser_source(bot: BotRecord) -> Source:
    if not bot.browser_enabled:
        return Source("browser", False, "unavailable", False, "browser tools are off for this bot")
    return Source("browser", True, "available", True, None)


async def sources(bot_id: str) -> list[Source]:
    """List the sources this host can offer a bot right now (D1/D3/D8)."""
    bot = await _known_bot(bot_id)
    settings = await asyncio.to_thread(Settings.load)
    platform = host_platform()
    if settings.screen.test_pattern:
        host = Source("host", True, "available", True, "test pattern")
    elif platform == "darwin":
        if settings.screen.enabled is False:
            host = Source("host", False, "unavailable", False, "screen capture is turned off")
        elif not screen_recording_allowed():
            host = Source(
                "host",
                False,
                "needs_permission",
                False,
                "Screen Recording permission is needed",
            )
        else:
            can_control = accessibility_allowed()
            host = Source(
                "host",
                True,
                "available",
                can_control,
                None if can_control else "Accessibility permission is needed for control",
            )
    elif platform.startswith("linux"):
        desktop_list = _linux_sources(settings, bot)
        return [*desktop_list]
    else:
        host = Source(
            "host",
            False,
            "unavailable",
            False,
            "screen capture is not supported on this host",
        )
    if platform != "darwin":
        return [host, _browser_source(bot)]
    return [host, _browser_source(bot)]


def _find(sources_list: list[Source], source: SourceName) -> Source | None:
    for item in sources_list:
        if item.source == source:
            return item
    return None


def _protocol_error(code: str, message: str) -> ProtocolError:
    return ProtocolError(cast("ErrorCode", code), message)


async def _owner_hook(owner: object) -> None:
    owner_id = id(owner)
    _hooked_owners.discard(owner_id)
    for session_id in [sid for sid, item in _sessions.items() if item.owner is owner]:
        await _finish(session_id, reason="closed")


def _hook_owner(owner: object) -> None:
    owner_id = id(owner)
    if owner_id in _hooked_owners:
        return
    on_close = getattr(owner, "on_close", None)
    if not callable(on_close):
        return
    _hooked_owners.add(owner_id)
    on_close(lambda owner=owner: _owner_hook(owner))


async def _finish(session_id: str, *, reason: str = "closed", audit: bool = True) -> bool:
    live = _sessions.pop(session_id, None)
    if live is None:
        return False
    async with db_session() as session:
        row = await session.get(ScreenSession, session_id)
        if row is not None and row.ended_at is None:
            row.ended_at = utcnow()
            await session.commit()
    if live.control_on:
        await _release_control(live)
    await indicator.hide(live.hub, session_id)
    if audit:
        await screen_audit.record(
            live.hub,
            "screen.close",
            session_id=session_id,
            bot_id=live.bot_id,
            device_id=live.device_id,
            source=live.source,
            mode=live.mode,
        )
    logger.info(
        "screen session ended: session={session_id} source={source} reason={reason}",
        session_id=session_id,
        source=live.source,
        reason=reason,
    )
    return True


async def _release_control(live: _Live) -> bool:
    """Return whether the bot is still paused by another control session."""
    try:
        await control.release_held(
            live.bot_id, live.source, live.session_id, live.width, live.height
        )
    except Exception:  # noqa: BLE001 — teardown must not block session close
        logger.warning("screen held-input release failed")
    still_controlled = any(
        item.control_on and item.bot_id == live.bot_id for item in _sessions.values()
    )
    if not still_controlled:
        control.set_paused(live.bot_id, False)
    return still_controlled


async def open_screen(
    ctx: _Ctx,
    *,
    bot_id: str,
    source: SourceName,
    mode: ScreenMode,
) -> tuple[str, dict[str, object]]:
    scope = ctx.scope
    if mode == "control" and scope != "owner":
        raise _protocol_error("forbidden", "taking control requires the owner scope")
    if scope != "owner":
        raise _protocol_error("forbidden", "screen sessions require the owner scope")
    await _known_bot(bot_id)
    available = await sources(bot_id)
    found = _find(available, source)
    if found is None or not found.available:
        reason = found.reason if found is not None else "source is unavailable"
        code = (
            "needs_permission" if found and found.status == "needs_permission" else "not_available"
        )
        raise _protocol_error(code, reason or "source is unavailable")
    if mode == "control" and not found.control:
        raise _protocol_error(
            "control_unavailable",
            found.reason or "this source cannot be controlled",
        )
    hub = ctx.hub
    device_id = ctx.device_id
    session_id = new_id("scr_")
    now = utcnow()
    async with db_session() as session:
        session.add(
            ScreenSession(
                id=session_id,
                bot_id=bot_id,
                device_id=device_id,
                source=source,
                mode=mode,
                started_at=now,
                ended_at=None,
            )
        )
        await session.commit()
    live = _Live(
        session_id=session_id,
        bot_id=bot_id,
        device_id=device_id,
        source=source,
        mode=mode,
        owner=ctx,
        hub=hub,
        control_on=mode == "control",
        control_available=found.control,
    )
    _sessions[session_id] = live
    _hook_owner(ctx)
    if live.control_on:
        control.set_paused(bot_id, True)
    await indicator.show(
        hub,
        session_id=session_id,
        bot_id=bot_id,
        source=source,
        mode=mode,
        control=live.control_on,
    )
    await screen_audit.record(
        hub,
        "screen.open",
        session_id=session_id,
        bot_id=bot_id,
        device_id=device_id,
        source=source,
        mode=mode,
    )
    signal: dict[str, object] = {
        "kind": "screen",
        "session_id": session_id,
        "source": source,
        "mode": mode,
    }
    return session_id, signal


async def control_session(
    ctx: _Ctx,
    *,
    session_id: str,
    on: bool,
) -> tuple[bool, bool]:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "taking control requires the owner scope")
    live = _sessions.get(session_id)
    if live is None:
        raise _protocol_error("not_found", "screen session not found")
    if on:
        if not live.control_available:
            raise _protocol_error("control_unavailable", "this source cannot be controlled")
        live.control_on = True
        control.set_paused(live.bot_id, True)
    else:
        live.control_on = False
        still = await _release_control(live)
        if not still:
            control.set_paused(live.bot_id, False)
    await indicator.update(live.hub, session_id, control=live.control_on)
    return live.control_on, control.is_paused(live.bot_id)


async def close_session(ctx: _Ctx, *, session_id: str) -> bool:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "closing a screen session requires the owner scope")
    return await _finish(session_id, reason="closed")


async def send_input(
    ctx: _Ctx,
    *,
    session_id: str,
    event: dict[str, JsonValue],
) -> bool:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "screen input requires the owner scope")
    live = _sessions.get(session_id)
    if live is None:
        raise _protocol_error("not_found", "screen session not found")
    if not live.control_on:
        raise _protocol_error("not_interactive", "take control before sending input")
    try:
        clean = control.validate_event(event)
    except ComputerError as exc:
        raise _protocol_error(exc.code, exc.message) from None
    control.remember_held(session_id, clean)
    try:
        await control.inject_input(live.bot_id, live.source, clean, live.width, live.height)
    except ComputerError as exc:
        raise _protocol_error(exc.code, exc.message) from None
    except Exception:  # noqa: BLE001 — never return raw driver errors to clients
        logger.warning("screen input injection failed")
        raise _protocol_error("input_failed", "could not send input to the screen") from None
    control.mark_held_for_release(session_id, clean)
    return True


async def snapshot(bot_id: str, source: SourceName) -> dict[str, object]:
    await _known_bot(bot_id)
    _ = source
    return {
        "mime": "image/jpeg",
        "data": base64.b64encode(_FALLBACK_JPEG).decode("ascii"),
        "width": _JPEG_WIDTH,
        "height": _JPEG_HEIGHT,
    }


async def stop_bot(ctx: _Ctx, *, bot_id: str, session_id: str | None = None) -> dict[str, object]:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "stopping a bot requires the owner scope")
    await _known_bot(bot_id)
    turn_id: str | None = None
    async with db_session() as session:
        found = await session.scalar(
            select(TurnRow)
            .join(AgentRow, TurnRow.agent_id == AgentRow.id)
            .where(
                AgentRow.bot_id == bot_id,
                TurnRow.status.in_(("running", "waiting", "queued")),
            )
            .order_by(TurnRow.started_at.desc())
            .limit(1)
        )
        if found is not None:
            turn_id = found.id
    status = "idle"
    if turn_id is not None:
        from sevn.runtime.worker import current

        worker = current()
        if worker is not None:
            try:
                status = await worker.cancel(turn_id)
            except Exception as exc:  # noqa: BLE001 — fall back to the durable cancel
                logger.warning(
                    "screen stop_bot worker cancel failed: {kind}",
                    kind=type(exc).__name__,
                )
                status = ""
        if status in {"", "running"}:
            from sevn.runtime.turn_end import (
                persist_queued_cancel,
                persist_running_cancel,
            )

            hub = ctx.hub
            try:
                if await persist_running_cancel(hub, turn_id) or await persist_queued_cancel(
                    hub, turn_id
                ):
                    status = "cancelled"
            except Exception as exc:  # noqa: BLE001 — incomplete fixtures or a live turn
                logger.warning(
                    "screen stop_bot durable cancel failed: {kind}",
                    kind=type(exc).__name__,
                )
            if status != "cancelled":
                async with db_session() as session:
                    row = await session.get(TurnRow, turn_id)
                    if row is not None and row.status in {"running", "waiting", "queued"}:
                        row.status = "cancelled"
                        row.finished_at = utcnow()
                        await session.commit()
                        status = "cancelled"
    for live in list(_sessions.values()):
        if live.bot_id != bot_id:
            continue
        if session_id is not None and live.session_id != session_id:
            continue
        if live.control_on:
            live.control_on = False
            await _release_control(live)
            await indicator.update(live.hub, live.session_id, control=False)
        if session_id is not None and live.session_id == session_id:
            await _finish(live.session_id, reason="stopped")
    control.set_paused(bot_id, False)
    return {
        "turn_id": turn_id,
        "status": status,
        "cancelled": status == "cancelled",
    }


__all__ = [
    "Source",
    "accessibility_allowed",
    "close_session",
    "control_session",
    "host_platform",
    "is_paused",
    "open_screen",
    "screen_recording_allowed",
    "send_input",
    "snapshot",
    "sources",
    "stop_bot",
]
