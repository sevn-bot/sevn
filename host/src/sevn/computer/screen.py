"""Screen sources, viewing sessions, control and audit (plan 0075 D1,D3-D8).

The host owns the session row, indicator state, pause flag and audit trail. Frame
capture and input injection run in sevn-link / the control backends; this module
validates every call, checks capability and owner scope on every input, and ends
sessions when their protocol session closes or the link drops.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import json
import os
import sys
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast

from sqlalchemy import case, select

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
from sevn.protocol.session import Session
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import ScreenSession
from sevn.store.models import Turn as TurnRow

type SourceName = Literal["host", "browser", "desktop"]
type ScreenMode = Literal["view", "control"]
type SourceStatus = Literal["available", "needs_permission", "unavailable"]

_DEFAULT_WIDTH: Final = 1280
_DEFAULT_HEIGHT: Final = 720
_DIMENSION_CACHE_TTL_S: Final[float] = 1.0
_TEST_PATTERN_SIZE: Final = (640, 360)
_JPEG_SOF_MARKERS: Final = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read width and height from a JPEG SOF marker without external libraries."""
    if not data.startswith(b"\xff\xd8"):
        return None
    index = 2
    while index + 4 <= len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        index += 2
        if marker in {0xD8, 0xD9}:
            continue
        if index + 2 > len(data):
            break
        length = int.from_bytes(data[index : index + 2], "big")
        if marker in _JPEG_SOF_MARKERS:
            if index + 7 <= len(data):
                height = int.from_bytes(data[index + 3 : index + 5], "big")
                width = int.from_bytes(data[index + 5 : index + 7], "big")
                if width > 0 and height > 0:
                    return width, height
            return None
        if length < 2:
            break
        index += length
    return None


_WAYLAND_REASON: Final = "Wayland portal control is unavailable (view-only)"
_WAYLAND_UNAVAILABLE_REASON: Final = (
    "Wayland desktop capture requires the XDG desktop portal, which is not implemented"
)
_RESTRICTED_CONTROL_REASON: Final = (
    "remote control is unavailable under the restricted host profile"
)
_RESTRICTED_BROWSER_REASON: Final = "the browser is off under the restricted host profile"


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
    test_pattern: bool = False
    dimensions_at: float | None = None


_sessions: dict[str, _Live] = {}
_hooked_owners: set[int] = set()
_input_locks: dict[str, asyncio.Lock] = {}
_teardowns: set[asyncio.Task[Any]] = set()


def _input_lock(session_id: str) -> asyncio.Lock:
    lock = _input_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _input_locks[session_id] = lock
    return lock


async def _uninterrupted[T](step: Coroutine[Any, Any, T]) -> T:
    """Finish ``step`` even when the caller is cancelled because its connection dropped.

    A teardown that stops halfway leaves the bot paused and mouse buttons held, and no
    session is left to clean them up.
    """
    task = asyncio.create_task(step)
    _teardowns.add(task)
    task.add_done_callback(_teardowns.discard)
    return await asyncio.shield(task)


def _clear_pause_unless_controlled(bot_id: str) -> None:
    if not any(item.control_on and item.bot_id == bot_id for item in _sessions.values()):
        control.set_paused(bot_id, False)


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


def _linux_sources(settings: Settings, bot: BotRecord, *, restricted: bool) -> list[Source]:
    if settings.screen.enabled is False:
        return [
            Source("desktop", False, "unavailable", False, "screen capture is turned off"),
            _browser_source(bot, restricted=restricted),
        ]
    if settings.screen.test_pattern:
        return [
            Source(
                "desktop",
                True,
                "available",
                not restricted,
                _RESTRICTED_CONTROL_REASON if restricted else None,
            ),
            _browser_source(bot, restricted=restricted),
        ]
    display = os.environ.get("DISPLAY", "").strip()
    wayland = (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
        or os.environ.get("WAYLAND_DISPLAY", "").strip() != ""
    )
    if not display and not wayland:
        desktop = Source("desktop", False, "unavailable", False, "no display is available")
    elif wayland and not display:
        desktop = Source("desktop", False, "unavailable", False, _WAYLAND_UNAVAILABLE_REASON)
    elif wayland:
        desktop = Source("desktop", True, "available", False, _WAYLAND_REASON)
    else:
        desktop = Source(
            "desktop",
            True,
            "available",
            not restricted,
            _RESTRICTED_CONTROL_REASON if restricted else None,
        )
    return [desktop, _browser_source(bot, restricted=restricted)]


def _browser_source(bot: BotRecord, *, restricted: bool = False) -> Source:
    if not bot.browser_enabled:
        return Source("browser", False, "unavailable", False, "browser tools are off for this bot")
    if restricted:
        # The browser refuses views and captures there too (`browser_allowed`).
        return Source("browser", False, "unavailable", False, _RESTRICTED_BROWSER_REASON)
    return Source("browser", True, "available", True)


async def sources(bot_id: str) -> list[Source]:
    """List the sources this host can offer a bot right now (D1/D3/D8)."""
    from sevn.control.native import restricted_host

    bot = await _known_bot(bot_id)
    settings = await asyncio.to_thread(Settings.load)
    restricted = await restricted_host()
    platform = host_platform()
    if platform.startswith("linux"):
        return _linux_sources(settings, bot, restricted=restricted)
    if settings.screen.enabled is False:
        host = Source("host", False, "unavailable", False, "screen capture is turned off")
    elif settings.screen.test_pattern:
        host = Source(
            "host",
            True,
            "available",
            not restricted,
            _RESTRICTED_CONTROL_REASON if restricted else "test pattern",
        )
    elif platform == "darwin":
        if not screen_recording_allowed():
            host = Source(
                "host",
                False,
                "needs_permission",
                False,
                "Screen Recording permission is needed",
            )
        else:
            can_control = accessibility_allowed() and not restricted
            host = Source(
                "host",
                True,
                "available",
                can_control,
                None
                if can_control
                else (
                    _RESTRICTED_CONTROL_REASON
                    if restricted
                    else "Accessibility permission is needed for control"
                ),
            )
    else:
        host = Source(
            "host",
            False,
            "unavailable",
            False,
            "screen capture is not supported on this host",
        )
    return [host, _browser_source(bot, restricted=restricted)]


def _find(sources_list: list[Source], source: SourceName) -> Source | None:
    for item in sources_list:
        if item.source == source:
            return item
    return None


def error_code(code: str) -> ErrorCode:
    """Map a screen/control failure onto the protocol's declared error codes."""
    match code:
        case "forbidden":
            return "forbidden"
        case "not_found":
            return "not_found"
        case "invalid_params":
            return "invalid_params"
        case "not_interactive":
            return "not_interactive"
        case "needs_permission":
            return "needs_permission"
        case "not_available":
            return "not_available"
        case "control_unavailable":
            return "control_unavailable"
        case "unsupported_platform":
            return "unsupported_platform"
        case "input_failed":
            return "input_failed"
        case "link_unavailable":
            return "link_unavailable"
        case _:
            return "internal"


def _protocol_error(code: ErrorCode, message: str) -> ProtocolError:
    return ProtocolError(code, message)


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


def _require_owner(ctx: _Ctx, live: _Live) -> None:
    """A screen session is owned by the authenticated connection that opened it."""
    if live.owner is not ctx:
        raise _protocol_error("forbidden", "screen session belongs to another connection")


def _ctx_closed(ctx: object) -> bool:
    return bool(getattr(ctx, "closed", False))


async def _mark_screen_ended(session_id: str) -> None:
    async with db_session() as session:
        row = await session.get(ScreenSession, session_id)
        if row is not None and row.ended_at is None:
            row.ended_at = utcnow()
            await session.commit()


async def _finish(session_id: str, *, reason: str = "closed", audit: bool = True) -> bool:
    live = _sessions.pop(session_id, None)
    if live is None:
        return False
    await _uninterrupted(_tear_down(live, reason=reason, audit=audit))
    return True


async def end_video_sessions(owner: object) -> None:
    """End the views whose video stopped, so nobody controls a frozen picture."""
    lost = [item for item in _sessions.values() if _needs_video(item) and item.owner is owner]
    if not lost:
        return
    # All at once: a view still listed while another closes would start the capture again,
    # for example right after someone chose Stop Sharing.
    for live in lost:
        _sessions.pop(live.session_id, None)
    await _uninterrupted(_tear_down_lost(owner, lost))


async def _tear_down_lost(owner: object, lost: list[_Live]) -> None:
    await _sync_owner_attach(owner)
    for live in lost:
        try:
            await _tear_down(live, reason="capture_lost", audit=True, sync_attach=False)
        except Exception:  # noqa: BLE001 — one failed teardown must not skip the others
            logger.warning("screen teardown failed: {session_id}", session_id=live.session_id)


async def _tear_down(live: _Live, *, reason: str, audit: bool, sync_attach: bool = True) -> None:
    session_id = live.session_id
    # A database failure must not leave control paused, inputs held or the indicator open.
    with contextlib.suppress(Exception):
        await _mark_screen_ended(session_id)
    if live.control_on:
        await _release_control(live)
    try:
        await indicator.hide(live.hub, session_id)
    except Exception:  # noqa: BLE001 — teardown must continue past an indicator failure
        logger.warning("screen indicator hide failed: {session_id}", session_id=session_id)
    if sync_attach and _needs_video(live):
        await _sync_owner_attach(live.owner)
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
    _input_locks.pop(session_id, None)
    logger.info(
        "screen session ended: session={session_id} source={source} reason={reason}",
        session_id=session_id,
        source=live.source,
        reason=reason,
    )


async def _release_control(live: _Live) -> bool:
    """Return whether the bot is still paused by another control session."""
    async with _input_lock(live.session_id):
        width, height = await _refresh_live_dimensions(live)
        try:
            await control.release_held(live.bot_id, live.source, live.session_id, width, height)
        except Exception:  # noqa: BLE001 — teardown must not block session close
            logger.warning("screen held-input release failed")
    still_controlled = any(
        item.control_on and item.bot_id == live.bot_id for item in _sessions.values()
    )
    if not still_controlled:
        control.set_paused(live.bot_id, False)
    return still_controlled


async def _link_screen_attach(owner: object, attach: bool) -> None:
    """Tell sevn-link whether this owner connection still wants the video track."""
    from sevn.transports import link as link_transport

    supervisor = link_transport.active()
    if supervisor is None or not supervisor.enabled:
        if attach:
            raise _protocol_error(
                "not_available", "screen video requires an active sevn-link transport"
            )
        return
    try:
        await supervisor.screen_attach(cast("Session", owner), attach)
    except link_transport.ScreenAttachError as exc:
        if not attach:
            logger.warning("screen link detach failed: {code}", code=exc.code)
            return
        raise _protocol_error(error_code(exc.code), exc.message) from None
    except Exception:  # noqa: BLE001 — attach fails closed; raw transport errors are hidden
        if not attach:
            logger.warning("screen link detach failed")
            return
        raise _protocol_error("not_available", "could not start screen capture") from None


def _needs_video(live: _Live) -> bool:
    return live.source in {"host", "desktop"}


async def _sync_owner_attach(owner: object, *, strict: bool = False) -> None:
    wanted = any(_needs_video(item) and item.owner is owner for item in _sessions.values())
    try:
        await _link_screen_attach(owner, wanted)
    except ProtocolError:
        if strict and wanted:
            raise
        logger.warning("screen link attach update failed")


async def _browser_viewport(bot_id: str) -> tuple[int, int] | None:
    found: list[tuple[int, int]] = []
    with contextlib.suppress(Exception):
        from sevn.browser.tools import require_browser_enabled, view_session

        await require_browser_enabled(bot_id)
        session = await view_session(bot_id)
        if session is not None:
            result = await session.send(
                "Runtime.evaluate",
                {
                    "expression": (
                        "({width: window.innerWidth || document.documentElement.clientWidth,"
                        " height: window.innerHeight || document.documentElement.clientHeight})"
                    ),
                    "returnByValue": True,
                },
            )
            remote = result.get("result")
            if isinstance(remote, dict):
                value = cast("dict[str, object]", remote).get("value")
                if isinstance(value, dict):
                    body = cast("dict[str, object]", value)
                    width = body.get("width")
                    height = body.get("height")
                    if (
                        isinstance(width, int | float)
                        and isinstance(height, int | float)
                        and width > 0
                        and height > 0
                    ):
                        found.append((int(width), int(height)))
    return found[0] if found else None


def _mac_display_size() -> tuple[int, int] | None:
    """Logical display bounds in points (what CGEvent mouse coordinates use)."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

        class CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        class CGSize(ctypes.Structure):
            _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

        class CGRect(ctypes.Structure):
            _fields_ = [("origin", CGPoint), ("size", CGSize)]

        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayBounds.restype = CGRect
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        rect = cg.CGDisplayBounds(cg.CGMainDisplayID())
        width = round(rect.size.width)
        height = round(rect.size.height)
        if width > 0 and height > 0:
            return width, height
    except (OSError, AttributeError):
        return None
    return None


def _x11_display_size() -> tuple[int, int] | None:
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XDisplayWidth.restype = ctypes.c_int
        x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XDisplayHeight.restype = ctypes.c_int
        x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XDefaultScreen.restype = ctypes.c_int
        x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = x11.XOpenDisplay(None)
        if not display:
            return None
        try:
            screen = x11.XDefaultScreen(display)
            width = int(x11.XDisplayWidth(display, screen))
            height = int(x11.XDisplayHeight(display, screen))
            if width > 0 and height > 0:
                return width, height
        finally:
            x11.XCloseDisplay(display)
    except (OSError, AttributeError):
        return None
    return None


async def _current_source_dimensions(
    bot_id: str, source: SourceName, *, test_pattern: bool
) -> tuple[int, int] | None:
    if source == "browser":
        return await _browser_viewport(bot_id)
    if test_pattern:
        return _TEST_PATTERN_SIZE
    platform = host_platform()
    if platform == "darwin":
        return _mac_display_size()
    if platform.startswith("linux"):
        return await asyncio.to_thread(_x11_display_size)
    return None


async def _source_dimensions(
    bot_id: str, source: SourceName, settings: Settings
) -> tuple[int, int] | None:
    return await _current_source_dimensions(
        bot_id, source, test_pattern=settings.screen.test_pattern
    )


async def _refresh_live_dimensions(live: _Live) -> tuple[int, int]:
    """Return live width/height, refreshing briefly cached source dimensions."""
    now = time.monotonic()
    if live.dimensions_at is not None and now - live.dimensions_at < _DIMENSION_CACHE_TTL_S:
        return live.width, live.height
    size = await _current_source_dimensions(
        live.bot_id, live.source, test_pattern=live.test_pattern
    )
    if size is not None and size != (live.width, live.height):
        live.width, live.height = size
    live.dimensions_at = time.monotonic()
    return live.width, live.height


def _require_still_open(ctx: _Ctx, live: _Live) -> None:
    """Refuse a view that ended while it was opening (Stop bot, a lost capture, a closed client)."""
    if _ctx_closed(ctx):
        raise _protocol_error("forbidden", "connection closed")
    if _sessions.get(live.session_id) is not live:
        raise _protocol_error("not_found", "the screen session ended while it was opening")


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
    settings = await asyncio.to_thread(Settings.load)
    size = await _source_dimensions(bot_id, source, settings)
    if _ctx_closed(ctx):
        raise _protocol_error("forbidden", "connection closed")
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
        width=size[0] if size is not None else _DEFAULT_WIDTH,
        height=size[1] if size is not None else _DEFAULT_HEIGHT,
        test_pattern=settings.screen.test_pattern,
        dimensions_at=time.monotonic(),
    )
    _sessions[session_id] = live
    if not _ctx_closed(ctx):
        _hook_owner(ctx)
    if live.control_on:
        control.set_paused(bot_id, True)
    try:
        _require_still_open(ctx, live)
        await indicator.show(
            hub,
            session_id=session_id,
            bot_id=bot_id,
            source=source,
            mode=mode,
            control=live.control_on,
        )
        _require_still_open(ctx, live)
        await screen_audit.record(
            hub,
            "screen.open",
            session_id=session_id,
            bot_id=bot_id,
            device_id=device_id,
            source=source,
            mode=mode,
        )
        _require_still_open(ctx, live)
        if _needs_video(live):
            try:
                await _sync_owner_attach(ctx, strict=True)
            except ProtocolError:
                await _finish(session_id, reason="capture_failed")
                raise
        _require_still_open(ctx, live)
    except BaseException:
        await _finish(session_id, reason="failed")
        raise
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
    _require_owner(ctx, live)
    if on:
        from sevn.control.native import restricted_host

        restricted = await restricted_host()
        if _sessions.get(session_id) is not live:
            raise _protocol_error("not_found", "screen session not found")
        if restricted:
            raise _protocol_error("control_unavailable", _RESTRICTED_CONTROL_REASON)
        if not live.control_available:
            raise _protocol_error("control_unavailable", "this source cannot be controlled")
        live.control_on = True
        control.set_paused(live.bot_id, True)
        try:
            await _refresh_live_dimensions(live)
        except BaseException:
            live.control_on = False
            _clear_pause_unless_controlled(live.bot_id)
            raise
        if _sessions.get(session_id) is not live:
            _clear_pause_unless_controlled(live.bot_id)
            raise _protocol_error("not_found", "screen session not found")
    else:
        live.control_on = False
        still = await _uninterrupted(_release_control(live))
        if not still:
            control.set_paused(live.bot_id, False)
    await indicator.update(live.hub, session_id, control=live.control_on)
    if on and _sessions.get(session_id) is not live:
        _clear_pause_unless_controlled(live.bot_id)
        raise _protocol_error("not_found", "screen session not found")
    return live.control_on, control.is_paused(live.bot_id)


async def close_session(ctx: _Ctx, *, session_id: str) -> bool:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "closing a screen session requires the owner scope")
    live = _sessions.get(session_id)
    if live is not None:
        _require_owner(ctx, live)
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
    _require_owner(ctx, live)
    from sevn.control.native import restricted_host

    if await restricted_host():
        raise _protocol_error("control_unavailable", _RESTRICTED_CONTROL_REASON)
    if not live.control_on:
        raise _protocol_error("not_interactive", "take control before sending input")
    try:
        clean = control.validate_event(event)
    except ComputerError as exc:
        raise _protocol_error(error_code(exc.code), exc.message) from None
    width, height = await _refresh_live_dimensions(live)
    async with _input_lock(session_id):
        current = _sessions.get(session_id)
        if current is not live:
            raise _protocol_error("not_found", "screen session not found")
        if await restricted_host():
            raise _protocol_error("control_unavailable", _RESTRICTED_CONTROL_REASON)
        if not live.control_on:
            raise _protocol_error("not_interactive", "take control before sending input")
        newly_held = control.remember_held(session_id, clean)
        try:
            with control.input_session(session_id):
                await control.inject_input(live.bot_id, live.source, clean, width, height)
        except ComputerError as exc:
            if newly_held:
                control.forget_held(session_id, clean)
            raise _protocol_error(error_code(exc.code), exc.message) from None
        except Exception:  # noqa: BLE001 — never return raw driver errors to clients
            if newly_held:
                control.forget_held(session_id, clean)
            logger.warning("screen input injection failed")
            raise _protocol_error("input_failed", "could not send input to the screen") from None
        control.mark_held_for_release(session_id, clean)
        return True


def _sidecar_failure(stderr: bytes) -> tuple[ErrorCode, str]:
    text = stderr.decode("utf-8", errors="replace").strip()
    line = next((item.strip() for item in reversed(text.splitlines()) if item.strip()), "")
    prefix = "sevn-link selftest:"
    if line.startswith(prefix):
        line = line[len(prefix) :].strip()
    message = line[:300] or "could not capture the screen"
    code: ErrorCode = "needs_permission" if "permission" in message.lower() else "not_available"
    return code, message


async def _capture_sidecar_jpeg(source: str, settings: Settings) -> dict[str, object]:
    from sevn.transports import link as link_transport

    binary = link_transport.binary_path(settings)
    if binary is None or not await asyncio.to_thread(Path(binary).is_file):
        raise _protocol_error("not_available", "screen capture helper is unavailable")
    try:
        process = await asyncio.create_subprocess_exec(
            str(binary),
            "selftest",
            "capture-jpeg",
            "--screen-source",
            source,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        raise _protocol_error(
            "not_available", "could not start the screen capture helper"
        ) from None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10.0)
    except TimeoutError:
        raise _protocol_error("not_available", "screen capture timed out") from None
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0:
        code, message = _sidecar_failure(stderr)
        raise _protocol_error(code, message)
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        body = cast("dict[str, object]", payload)
        encoded = body.get("data")
        if isinstance(encoded, str):
            try:
                data = base64.b64decode(encoded, validate=True)
            except ValueError:
                data = b""
            dims = _jpeg_dimensions(data)
            if dims is not None:
                return {
                    "mime": "image/jpeg",
                    "data": base64.b64encode(data).decode("ascii"),
                    "width": dims[0],
                    "height": dims[1],
                }
    raise _protocol_error("not_available", "screen capture returned no image")


async def _capture_browser_jpeg(bot_id: str) -> dict[str, object]:
    from sevn.browser.errors import BrowserError
    from sevn.browser.tools import view_session

    try:
        session = await view_session(bot_id)
    except BrowserError as exc:
        raise _protocol_error("not_available", exc.message) from None
    except Exception:  # noqa: BLE001 — browser access fails closed with a typed reason
        logger.warning("browser snapshot session lookup failed")
        raise _protocol_error("not_available", "could not access the browser view") from None
    if session is None:
        raise _protocol_error("not_available", "the bot's browser is not running")
    try:
        result = await session.send("Page.captureScreenshot", {"format": "jpeg", "quality": 60})
    except Exception:  # noqa: BLE001 — browser capture fails closed with a typed reason
        logger.warning("browser snapshot capture failed")
        raise _protocol_error("not_available", "could not capture the browser view") from None
    encoded = result.get("data")
    if isinstance(encoded, str):
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            data = b""
        dims = _jpeg_dimensions(data)
        if dims is not None:
            return {
                "mime": "image/jpeg",
                "data": base64.b64encode(data).decode("ascii"),
                "width": dims[0],
                "height": dims[1],
            }
    raise _protocol_error("not_available", "could not capture the browser view")


async def _capture_source_jpeg(
    bot_id: str, source: SourceName, settings: Settings
) -> dict[str, object] | None:
    if source == "browser":
        return await _capture_browser_jpeg(bot_id)
    sidecar_source = "test-pattern" if settings.screen.test_pattern else source
    return await _capture_sidecar_jpeg(sidecar_source, settings)


async def snapshot(bot_id: str, source: SourceName) -> dict[str, object]:
    await _known_bot(bot_id)
    settings = await asyncio.to_thread(Settings.load)
    available = await sources(bot_id)
    found = _find(available, source)
    if found is None or not found.available:
        reason = found.reason if found is not None else "source is unavailable"
        code: ErrorCode = (
            "needs_permission"
            if found is not None and found.status == "needs_permission"
            else "not_available"
        )
        raise _protocol_error(code, reason or "source is unavailable")
    captured = await _capture_source_jpeg(bot_id, source, settings)
    if captured is None:
        raise _protocol_error("not_available", f"could not capture the {source} screen")
    return captured


async def close_orphaned_sessions(hub: Hub | None = None) -> int:
    """Close screen sessions left open by a previous host process."""
    now = utcnow()
    async with db_session() as session:
        rows = list(
            await session.scalars(select(ScreenSession).where(ScreenSession.ended_at.is_(None)))
        )
        for row in rows:
            row.ended_at = now
        await session.commit()
    for row in rows:
        await indicator.emit_event(
            hub,
            row.id,
            {
                "session_id": row.id,
                "bot_id": row.bot_id,
                "source": row.source,
                "mode": row.mode,
                "device_id": row.device_id,
                "control": False,
                "open": False,
            },
        )
    if rows:
        logger.info("closed {count} orphaned screen session(s) at startup", count=len(rows))
    return len(rows)


async def stop_bot(ctx: _Ctx, *, bot_id: str, session_id: str | None = None) -> dict[str, object]:
    if ctx.scope != "owner":
        raise _protocol_error("forbidden", "stopping a bot requires the owner scope")
    await _known_bot(bot_id)
    if session_id is not None:
        target = _sessions.get(session_id)
        if target is not None and target.owner is not ctx:
            _require_owner(ctx, target)
    async with db_session() as session:
        status_rank = case(
            (TurnRow.status == "running", 0),
            (TurnRow.status == "waiting", 1),
            else_=2,
        )
        rows = await session.execute(
            select(TurnRow.id, TurnRow.status)
            .join(AgentRow, TurnRow.agent_id == AgentRow.id)
            .where(
                AgentRow.bot_id == bot_id,
                TurnRow.status.in_(("running", "waiting", "queued")),
            )
            .order_by(status_rank, TurnRow.started_at.desc())
        )
        found = [(row[0], row[1]) for row in rows]
    # Several agents of one bot run at once, and any of them may be driving the computer.
    turn_ids = [turn for turn, state in found if state != "queued"] or [
        turn for turn, _ in found[:1]
    ]
    turn_id = turn_ids[0] if turn_ids else None
    status = "idle"
    cancel_failure: Exception | None = None
    for item in turn_ids:
        from sevn.domain.errors import DomainError
        from sevn.runtime.worker import cancel_turn

        try:
            outcome = await cancel_turn(ctx.hub, item)
            if item == turn_id:
                status = outcome
        except DomainError as exc:
            logger.warning(
                "screen stop_bot cancel failed: {code}",
                code=exc.code,
            )
            cancel_failure = cancel_failure or exc
        except Exception as exc:  # noqa: BLE001 — release control before reporting the failure
            logger.warning(
                "screen stop_bot cancel failed: {kind}",
                kind=type(exc).__name__,
            )
            cancel_failure = cancel_failure or _protocol_error(
                "internal",
                "could not stop the bot; its turn may still be running",
            )
    for live in list(_sessions.values()):
        if live.bot_id != bot_id:
            continue
        if session_id is not None and live.session_id != session_id:
            continue
        await _finish(live.session_id, reason="stopped")
    still_controlled = any(item.control_on and item.bot_id == bot_id for item in _sessions.values())
    control.set_paused(bot_id, still_controlled)
    if cancel_failure is not None:
        raise cancel_failure
    return {
        "turn_id": turn_id,
        "status": status,
        "cancelled": status == "cancelled",
    }


__all__ = [
    "Source",
    "accessibility_allowed",
    "close_orphaned_sessions",
    "close_session",
    "control_session",
    "error_code",
    "host_platform",
    "is_paused",
    "open_screen",
    "screen_recording_allowed",
    "send_input",
    "snapshot",
    "sources",
    "stop_bot",
]
