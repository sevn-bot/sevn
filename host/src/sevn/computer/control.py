"""Remote input validation, injection and the bot pause gate (plan 0075 D4, D5).

Normalized coordinates are 0..1 of the captured screen or page. Text and paste
are capped at 64 KiB, and typed text is never written to the audit log or to
logger records. Every held key or button is released when control ends.
"""

from __future__ import annotations

import asyncio
import ctypes
import math
import sys
from typing import Final, cast

from sevn.computer.errors import ComputerError
from sevn.contracts.errors import JsonValue
from sevn.log import logger

PASTE_LIMIT: Final[int] = 64 * 1024
TEXT_LIMIT: Final[int] = 64 * 1024
KEY_LIMIT: Final[int] = 64
PAUSED_MESSAGE: Final = (
    "the user has taken control of the screen; wait or ask them to hand back control"
)

#: ``computer.paused[bot_id]`` (D5): true while a user holds control.
paused: dict[str, bool] = {}
#: Held keys and mouse buttons per screen session, released on control-off/close.
_held: dict[str, dict[str, set[str]]] = {}

_EVENT_TYPES: Final = frozenset({"move", "down", "up", "wheel", "key", "text", "paste"})


def is_paused(bot_id: str) -> bool:
    return paused.get(bot_id, False)


def set_paused(bot_id: str, value: bool) -> None:
    if value:
        paused[bot_id] = True
    else:
        paused.pop(bot_id, None)


def clear_bot(bot_id: str) -> None:
    paused.pop(bot_id, None)
    for state in list(_held.values()):
        state["keys"].clear()
        state["buttons"].clear()


def _finite_number(
    event: dict[str, JsonValue], name: str, *, required: bool = True
) -> float | None:
    if name not in event or event[name] is None:
        if required:
            raise ComputerError("invalid_params", f"input {name} must be a number")
        return None
    value = event[name]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ComputerError("invalid_params", f"input {name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ComputerError("invalid_params", f"input {name} must be a finite number")
    return number


def _normalized(event: dict[str, JsonValue], name: str, *, required: bool = True) -> float | None:
    value = _finite_number(event, name, required=required)
    if value is not None and not 0.0 <= value <= 1.0:
        raise ComputerError("invalid_params", f"input {name} must be between 0 and 1")
    return value


def _string(event: dict[str, JsonValue], name: str, limit: int) -> str:
    value = event.get(name)
    if not isinstance(value, str) or value == "" or len(value) > limit:
        raise ComputerError("invalid_params", f"input {name} must be 1 to {limit} characters")
    return value


def validate_event(event: dict[str, JsonValue]) -> dict[str, object]:
    """Validate one D4 input event. Returns a clean copy without unknown fields."""
    kind = event.get("t")
    if kind is None:
        kind = event.get("type")
    if not isinstance(kind, str) or kind not in _EVENT_TYPES:
        raise ComputerError(
            "invalid_params", "input type must be move, down, up, wheel, key, text or paste"
        )
    clean: dict[str, object] = {"t": kind}
    match kind:
        case "move" | "down" | "up" | "wheel":
            clean["x"] = _normalized(event, "x")
            clean["y"] = _normalized(event, "y")
            if kind in {"down", "up"}:
                button = event.get("button")
                if button is not None and (
                    isinstance(button, bool) or not isinstance(button, int | str)
                ):
                    raise ComputerError("invalid_params", "input button must be a button id")
                if isinstance(button, str) and len(button) > 16:
                    raise ComputerError("invalid_params", "input button is too long")
                clean["button"] = button
            if kind == "wheel":
                for name in ("dx", "dy"):
                    value = _finite_number(event, name, required=False)
                    if value is not None and abs(value) > 100:
                        raise ComputerError("invalid_params", f"input {name} is out of range")
                    clean[name] = value or 0.0
        case "key":
            clean["key"] = _string(event, "key", KEY_LIMIT)
            mods = event.get("mods")
            if mods is not None:
                if not isinstance(mods, list) or any(
                    not isinstance(item, str) or len(item) > 16 for item in mods
                ):
                    raise ComputerError("invalid_params", "input mods must be key names")
                clean["mods"] = [str(item) for item in cast("list[object]", mods)]
        case "text" | "paste":
            text = event.get("text")
            if not isinstance(text, str):
                raise ComputerError("invalid_params", "input text must be a string")
            try:
                size = len(text.encode("utf-8"))
            except UnicodeEncodeError:
                raise ComputerError("invalid_params", "input text must be valid unicode") from None
            if size > PASTE_LIMIT:
                raise ComputerError("invalid_params", "input text must be at most 64 KiB")
            if text == "":
                raise ComputerError("invalid_params", "input text must not be empty")
            clean["text"] = text
        case _:
            raise ComputerError("invalid_params", "unsupported input type")
    return clean


def map_point(value: float, extent: int) -> int:
    """Map normalized 0..1 to a pixel, inclusive of the far edge."""
    if extent <= 1:
        return 0
    return max(0, min(extent - 1, int(value * extent)))


def _remember(session_id: str, kind: str, key: str) -> None:
    _held.setdefault(session_id, {"keys": set(), "buttons": set()})[kind].add(key)


def _release_state(session_id: str) -> dict[str, list[str]]:
    state = _held.pop(session_id, {"keys": set(), "buttons": set()})
    return {
        "keys": sorted(state["keys"]),
        "buttons": sorted(state["buttons"]),
    }


async def inject_input(
    bot_id: str,
    source: str,
    event: dict[str, object],
    width: int,
    height: int,
) -> None:
    """Deliver one validated input event to the chosen source (D4)."""
    if source == "browser":
        await _inject_browser(bot_id, event, width, height)
        return
    kind = cast("str", event["t"])
    x = cast("float", event.get("x", 0.0))
    y = cast("float", event.get("y", 0.0))
    if sys.platform == "darwin":
        await asyncio.to_thread(_inject_macos, event, x, y, width, height)
    elif sys.platform.startswith("linux"):
        await asyncio.to_thread(_inject_x11, event, x, y, width, height)
    else:
        raise ComputerError("unsupported_platform", "screen input is not supported here")
    _ = kind


async def _inject_browser(bot_id: str, event: dict[str, object], width: int, height: int) -> None:
    from sevn.browser.assist import dispatch_input, is_interactive
    from sevn.browser.tools import require_browser_enabled, view_session

    if not is_interactive(bot_id):
        raise ComputerError(
            "not_interactive", "the bot's browser takes input only while it asks for assist"
        )
    await require_browser_enabled(bot_id)
    session = await view_session(bot_id)
    if session is None:
        raise ComputerError("not_found", "the bot's browser is not running")
    kind = cast("str", event["t"])
    x = cast("float", event.get("x", 0.0)) * max(1, width)
    y = cast("float", event.get("y", 0.0)) * max(1, height)
    mapped: dict[str, object]
    if kind == "move":
        mapped = {"type": "move", "x": x, "y": y}
    elif kind in {"down", "up"}:
        mapped = {"type": "click", "x": x, "y": y}
    elif kind == "wheel":
        mapped = {
            "type": "scroll",
            "x": x,
            "y": y,
            "dx": cast("float", event.get("dx", 0.0)),
            "dy": cast("float", event.get("dy", 0.0)),
        }
    elif kind == "key":
        mapped = {"type": "key", "key": cast("str", event["key"])}
    else:
        mapped = {"type": "text", "text": cast("str", event["text"])}
    await dispatch_input(session, mapped)


def _inject_macos(event: dict[str, object], x: float, y: float, width: int, height: int) -> None:
    """CGEvent post (D4) on macOS; requires Accessibility permission."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    except OSError as exc:
        raise ComputerError("unsupported_platform", "CoreGraphics is unavailable") from exc

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        CGPoint,
        ctypes.c_uint32,
    ]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CFRelease.argtypes = [ctypes.c_void_p]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventKeyboardSetUnicodeString.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_uint16),
    ]

    point = CGPoint(map_point(x, width), map_point(y, height))
    kind = cast("str", event["t"])
    button = event.get("button", 0)
    button_id = 0 if button in (None, 0, "left") else 1 if button in (1, "right") else 2

    def post_mouse(phase: int, button: int) -> None:
        cg_event = cg.CGEventCreateMouseEvent(None, phase, point, button)
        if cg_event:
            cg.CGEventPost(0, cg_event)
            cg.CFRelease(cg_event)

    if kind == "move":
        post_mouse(5, 0)
    elif kind == "down":
        post_mouse(1 if button_id == 0 else 3 if button_id == 1 else 2, button_id)
    elif kind == "up":
        post_mouse(2 if button_id == 0 else 4 if button_id == 1 else 3, button_id)
    elif kind == "wheel":
        # Scroll event creation uses CGEventCreateScrollWheelEvent; normalized dy.
        cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        cg.CGEventCreateScrollWheelEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_int32,
        ]
        dy = int(cast("float", event.get("dy", 0.0)) * 10)
        scroll = cg.CGEventCreateScrollWheelEvent(None, 0, 1, dy)
        if scroll:
            cg.CGEventPost(0, scroll)
            cg.CFRelease(scroll)
    elif kind in {"text", "paste", "key"}:
        text = cast("str", event.get("text", event.get("key", "")))
        units = ctypes.create_string_buffer(text.encode("utf-16-le"))
        length = len(text.encode("utf-16-le")) // 2
        down = cg.CGEventCreateKeyboardEvent(None, 0, True)
        up = cg.CGEventCreateKeyboardEvent(None, 0, False)
        if down and up:
            cg.CGEventKeyboardSetUnicodeString(
                down, length, ctypes.cast(units, ctypes.POINTER(ctypes.c_uint16))
            )
            cg.CGEventKeyboardSetUnicodeString(
                up, length, ctypes.cast(units, ctypes.POINTER(ctypes.c_uint16))
            )
            cg.CGEventPost(0, down)
            cg.CGEventPost(0, up)
            cg.CFRelease(down)
            cg.CFRelease(up)


def _inject_x11(event: dict[str, object], x: float, y: float, width: int, height: int) -> None:
    """XTest fake input on Linux X11 / Xvfb (D4)."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xtst = ctypes.CDLL("libXtst.so.6")
    except OSError as exc:
        raise ComputerError("unsupported_platform", "XTest is unavailable") from exc
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XFlush.argtypes = [ctypes.c_void_p]
    xtst.XTestFakeMotionEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    xtst.XTestFakeButtonEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    display = x11.XOpenDisplay(None)
    if not display:
        raise ComputerError("unsupported_platform", "could not open the X11 display")
    try:
        kind = cast("str", event["t"])
        px, py = map_point(x, width), map_point(y, height)
        if kind in {"move", "down", "up", "wheel"}:
            xtst.XTestFakeMotionEvent(display, -1, px, py, 0)
        if kind in {"down", "up"}:
            raw_button = event.get("button")
            button = (
                raw_button
                if isinstance(raw_button, int) and not isinstance(raw_button, bool)
                else 1
            )
            xtst.XTestFakeButtonEvent(display, max(1, button + 1), 1 if kind == "down" else 0, 0)
        elif kind == "wheel":
            dy = cast("float", event.get("dy", 0.0))
            if dy != 0:
                button = 5 if dy > 0 else 4
                xtst.XTestFakeButtonEvent(display, button, 1, 0)
                xtst.XTestFakeButtonEvent(display, button, 0, 0)
        elif kind in {"key", "text", "paste"}:
            text = cast("str", event.get("text", event.get("key", "")))
            for char in text[:256]:
                keysym = x11.XStringToKeysym(char.encode("utf-8"))
                if keysym == 0:
                    continue
                code = x11.XKeysymToKeycode(display, keysym)
                if code:
                    xtst.XTestFakeKeyEvent(display, code, 1, 0)
                    xtst.XTestFakeKeyEvent(display, code, 0, 0)
        x11.XFlush(display)
    finally:
        x11.XCloseDisplay(display)


async def release_held(
    bot_id: str,
    source: str,
    session_id: str,
    width: int,
    height: int,
) -> None:
    """Release keys and buttons this session holds, without logging any text."""
    state = _release_state(session_id)
    if not state["keys"] and not state["buttons"]:
        return
    for key in state["keys"]:
        try:
            await inject_input(bot_id, source, {"t": "key", "key": key}, width, height)
        except Exception:  # noqa: BLE001 — teardown is best effort
            logger.warning("releasing held screen key failed")
    for button in state["buttons"]:
        try:
            await inject_input(
                bot_id,
                source,
                {"t": "up", "x": 0.0, "y": 0.0, "button": button},
                width,
                height,
            )
        except Exception:  # noqa: BLE001
            logger.warning("releasing held screen button failed")


def remember_held(session_id: str, event: dict[str, object]) -> None:
    kind = cast("str", event["t"])
    if kind == "key":
        _remember(session_id, "keys", cast("str", event["key"]))
    elif kind == "down":
        _remember(session_id, "buttons", str(event.get("button", 0)))


def mark_held_for_release(session_id: str, event: dict[str, object]) -> None:
    kind = cast("str", event["t"])
    if kind == "key":
        _held.get(session_id, {}).get("keys", set()).discard(cast("str", event["key"]))
    elif kind == "up":
        _held.get(session_id, {}).get("buttons", set()).discard(str(event.get("button", 0)))
