"""Remote input validation, injection and the bot pause gate (plan 0075 D4, D5).

Normalized coordinates are 0..1 of the captured screen or page. Text and paste
are capped at 64 KiB, and typed text is never written to the audit log or to
logger records. Key events are complete taps; every held mouse button is
released when control ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ctypes
import math
import sys
import threading
from collections.abc import Generator, Mapping, Sequence
from typing import Final, NamedTuple, cast

from sevn.computer.errors import ComputerError
from sevn.computer.mac_layout import SHORTCUT_MAX_AGE, TYPING_MAX_AGE, Layout, active_layout
from sevn.contracts.errors import JsonValue
from sevn.log import logger

PASTE_LIMIT: Final[int] = 64 * 1024
TEXT_LIMIT: Final[int] = 64 * 1024
KEY_LIMIT: Final[int] = 64
WHEEL_LIMIT: Final[float] = 10_000.0
MAC_UNICODE_CHUNK: Final[int] = 20
PAUSED_MESSAGE: Final = (
    "the user has taken control of the screen; wait or ask them to hand back control"
)

#: ``computer.paused[bot_id]`` (D5): true while a user holds control.
paused: dict[str, bool] = {}
#: Held mouse buttons per screen session, released on control-off/close.
_held: dict[str, set[str]] = {}
_held_points: dict[str, dict[str, tuple[float, float]]] = {}
_X11_WHEEL_STEP: Final[float] = 40.0
#: Pixel-delta remainders keyed by screen session id.
_x11_wheel_remaining: Final[dict[str, dict[str, float]]] = {}
_x11_wheel_lock = threading.Lock()
_releasing: Final[contextvars.ContextVar[bool]] = contextvars.ContextVar(
    "screen_releasing", default=False
)
_wheel_session: Final[contextvars.ContextVar[str]] = contextvars.ContextVar(
    "screen_wheel_session", default=""
)


@contextlib.contextmanager
def input_session(session_id: str) -> Generator[None]:
    """Scope wheel accumulation to one screen session across worker threads."""
    token = _wheel_session.set(session_id)
    try:
        yield
    finally:
        _wheel_session.reset(token)


def clear_x11_wheel(session_id: str) -> None:
    with _x11_wheel_lock:
        _x11_wheel_remaining.pop(session_id, None)


_EVENT_TYPES: Final = frozenset({"move", "down", "up", "wheel", "key", "text", "paste"})

_MAC_FLAGS: Final[dict[str, int]] = {
    "shift": 1 << 17,
    "ctrl": 1 << 18,
    "control": 1 << 18,
    "alt": 1 << 19,
    "option": 1 << 19,
    "opt": 1 << 19,
    "cmd": 1 << 20,
    "command": 1 << 20,
    "meta": 1 << 20,
    "super": 1 << 20,
    "fn": 1 << 23,
}

_MAC_KEYCODES: Final[dict[str, int]] = {
    "a": 0,
    "s": 1,
    "d": 2,
    "f": 3,
    "h": 4,
    "g": 5,
    "z": 6,
    "x": 7,
    "c": 8,
    "v": 9,
    "b": 11,
    "q": 12,
    "w": 13,
    "e": 14,
    "r": 15,
    "y": 16,
    "t": 17,
    "1": 18,
    "2": 19,
    "3": 20,
    "4": 21,
    "6": 22,
    "5": 23,
    "=": 24,
    "9": 25,
    "7": 26,
    "-": 27,
    "8": 28,
    "0": 29,
    "]": 30,
    "o": 31,
    "u": 32,
    "[": 33,
    "i": 34,
    "p": 35,
    "l": 37,
    "j": 38,
    "'": 39,
    "k": 40,
    ";": 41,
    "\\": 42,
    ",": 43,
    "/": 44,
    "n": 45,
    "m": 46,
    ".": 47,
    "`": 50,
    " ": 49,
    "enter": 36,
    "return": 36,
    "tab": 48,
    "space": 49,
    "backspace": 51,
    "delete": 117,
    "forwarddelete": 117,
    "forward_delete": 117,
    "escape": 53,
    "esc": 53,
    "left": 123,
    "arrowleft": 123,
    "right": 124,
    "arrowright": 124,
    "down": 125,
    "arrowdown": 125,
    "up": 126,
    "arrowup": 126,
    "home": 115,
    "end": 119,
    "pageup": 116,
    "pagedown": 121,
    "insert": 114,
    "help": 114,
    "f1": 122,
    "f2": 120,
    "f3": 99,
    "f4": 118,
    "f5": 96,
    "f6": 97,
    "f7": 98,
    "f8": 100,
    "f9": 101,
    "f10": 109,
    "f11": 103,
    "f12": 111,
}
_SHIFTED_BASE: Final[dict[str, str]] = {
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
    "_": "-",
    "+": "=",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "<": ",",
    ">": ".",
    "?": "/",
    "~": "`",
}
_X11_KEY_NAMES: Final[dict[str, str]] = {
    "enter": "Return",
    "return": "Return",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "forwarddelete": "Delete",
    "forward_delete": "Delete",
    "escape": "Escape",
    "esc": "Escape",
    "left": "Left",
    "arrowleft": "Left",
    "right": "Right",
    "arrowright": "Right",
    "up": "Up",
    "arrowup": "Up",
    "down": "Down",
    "arrowdown": "Down",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
    "insert": "Insert",
    "f1": "F1",
    "f2": "F2",
    "f3": "F3",
    "f4": "F4",
    "f5": "F5",
    "f6": "F6",
    "f7": "F7",
    "f8": "F8",
    "f9": "F9",
    "f10": "F10",
    "f11": "F11",
    "f12": "F12",
}
_MODIFIER_KEYS: Final = frozenset(
    {
        "shift",
        "shiftleft",
        "shiftright",
        "control",
        "controlleft",
        "controlright",
        "ctrl",
        "alt",
        "altleft",
        "altright",
        "option",
        "opt",
        "meta",
        "metaleft",
        "metaright",
        "cmd",
        "command",
        "super",
        "win",
        "fn",
    }
)
_X11_MODS: Final[dict[str, str]] = {
    "ctrl": "Control_L",
    "control": "Control_L",
    "shift": "Shift_L",
    "alt": "Alt_L",
    "option": "Alt_L",
    "opt": "Alt_L",
    "cmd": "Super_L",
    "command": "Super_L",
    "meta": "Super_L",
    "super": "Super_L",
}
#: Characters that are typed with a named key.
_X11_KEY_CHARS: Final[dict[int, str]] = {0xFF0D: "\n", 0xFF09: "\t"}
_X11_EURO: Final = 0x20AC
#: Keysyms older than Unicode ones: the high byte names the character set of the low byte.
_X11_LEGACY_CHARSETS: Final[dict[int, str]] = {
    0x01: "iso8859-2",
    0x02: "iso8859-3",
    0x03: "iso8859-4",
    0x05: "iso8859-6",
    0x06: "koi8-u",
    0x07: "iso8859-7",
    0x0C: "iso8859-8",
    0x13: "iso8859-15",
}
_X11_SHIFT_MASK: Final = 1
_X11_LEVEL3_SYM: Final = 0xFE03  # ISO_Level3_Shift, the AltGr key


def is_paused(bot_id: str) -> bool:
    return paused.get(bot_id, False)


def require_not_paused(bot_id: str) -> None:
    if paused.get(bot_id, False):
        raise ComputerError("paused_by_user", PAUSED_MESSAGE)


def set_paused(bot_id: str, value: bool) -> None:
    if value:
        paused[bot_id] = True
    else:
        paused.pop(bot_id, None)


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


def _click_count(event: Mapping[str, object]) -> int:
    value = event.get("click_count")
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3:
        raise ComputerError("invalid_params", "input click_count must be an integer from 1 to 3")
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
            if kind in {"move", "down", "up"}:
                button = event.get("button")
                if button is not None:
                    _check_button(button)
                if kind in {"down", "up"} or button is not None:
                    clean["button"] = button
                if kind in {"down", "up"}:
                    clean["click_count"] = _click_count(event)
            if kind == "wheel":
                for name in ("dx", "dy"):
                    value = _finite_number(event, name, required=False)
                    if value is not None and abs(value) > WHEEL_LIMIT:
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


def _remember(session_id: str, button: str) -> None:
    _held.setdefault(session_id, set()).add(button)


def _release_state(session_id: str) -> list[str]:
    return sorted(_held.pop(session_id, set()))


def _x11_wheel_clicks(session_id: str, axis: str, delta: float) -> int:
    with _x11_wheel_lock:
        remainder = _x11_wheel_remaining.setdefault(session_id, {"x": 0.0, "y": 0.0})
        total = remainder.get(axis, 0.0) + delta
        clicks = int(total / _X11_WHEEL_STEP)
        remainder[axis] = total - clicks * _X11_WHEEL_STEP
        return clicks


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
        layout = await _mac_layout_for(event)
        await asyncio.to_thread(_inject_macos, event, x, y, width, height, layout)
    elif sys.platform.startswith("linux"):
        await asyncio.to_thread(_inject_x11, event, x, y, width, height, _wheel_session.get())
    else:
        raise ComputerError("unsupported_platform", "screen input is not supported here")
    _ = kind


def _is_modifier_key(key: str) -> bool:
    return key.strip().lower() in _MODIFIER_KEYS


def _mod_names(event: dict[str, object]) -> list[str]:
    raw = event.get("mods")
    if not isinstance(raw, list):
        return []
    return [item.lower() for item in cast("list[object]", raw) if isinstance(item, str)]


def _mac_flags(mods: list[str]) -> int:
    flags = 0
    for name in mods:
        flags |= _MAC_FLAGS.get(name, 0)
    return flags


def _is_mac_shortcut(event: dict[str, object]) -> bool:
    return bool(_mac_flags(_mod_names(event)) & ~_MAC_FLAGS["shift"])


async def _mac_layout_for(event: dict[str, object]) -> Layout:
    key = event.get("key")
    if event["t"] != "key" or not isinstance(key, str) or len(key) != 1:
        return {}
    return await active_layout(SHORTCUT_MAX_AGE if _is_mac_shortcut(event) else TYPING_MAX_AGE)


def _mac_keycode(key: str, layout: Layout, *, shortcut: bool) -> tuple[int, int] | None:
    """The key and extra flags for ``key`` on ``layout``."""
    if len(key) != 1 or key == " ":
        code = _MAC_KEYCODES.get(key.lower())
        return None if code is None else (code, 0)
    if shortcut:
        key = key.lower()  # Caps Lock must not turn a shortcut into its Shift variant.
    found = layout.get(key)
    if found is not None:
        return found.code, _MAC_FLAGS["shift"] if found.shift else 0
    # Layouts without Latin letters keep the US keys for shortcuts, as macOS does.
    base = _SHIFTED_BASE.get(key, key.lower())
    code = _MAC_KEYCODES.get(base)
    if code is None:
        return None
    return code, _MAC_FLAGS["shift"] if base != key else 0


_BUTTON_NAMES: Final[dict[str, int]] = {
    "left": 0,
    "middle": 1,
    "right": 2,
    "back": 3,
    "forward": 4,
}


def _check_button(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ComputerError("invalid_params", "input button must be a button id")
    if isinstance(value, str):
        if len(value) > 16:
            raise ComputerError("invalid_params", "input button is too long")
        name = value.strip().lower()
        if name not in _BUTTON_NAMES and not (
            name.isascii() and name.isdigit() and 0 <= int(name) <= 4
        ):
            raise ComputerError(
                "invalid_params",
                "input button must be left, middle, right, back, forward or 0 to 4",
            )
    elif not 0 <= value <= 4:
        raise ComputerError(
            "invalid_params",
            "input button must be left, middle, right, back, forward or 0 to 4",
        )


def _button_id(value: object) -> int:
    """Normalize a DOM button id or button name to its DOM button id."""
    if isinstance(value, str):
        name = value.strip().lower()
        if name in _BUTTON_NAMES:
            return _BUTTON_NAMES[name]
        if name.isascii() and name.isdigit():
            return int(name)
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def _mac_button(value: object) -> tuple[int, int, int]:
    """Return (CGMouseButton, downEventType, upEventType) for a DOM button id."""
    number = _button_id(value)
    if number == 2:
        return 1, 3, 4
    if number == 1:
        return 2, 25, 26
    if number in {3, 4}:
        return number, 25, 26
    return 0, 1, 2


async def _inject_browser(bot_id: str, event: dict[str, object], width: int, height: int) -> None:
    from sevn.browser.assist import dispatch_input, is_interactive
    from sevn.browser.tools import require_browser_enabled, view_session

    # Ending an assist must not leave a button pressed that this session pressed itself.
    releasing = _releasing.get() and event["t"] == "up"
    if not releasing and not is_interactive(bot_id):
        raise ComputerError(
            "not_interactive", "the bot's browser takes input only while it asks for assist"
        )
    await require_browser_enabled(bot_id)
    session = await view_session(bot_id)
    if session is None:
        raise ComputerError("not_found", "the bot's browser is not running")
    kind = cast("str", event["t"])
    x = float(map_point(cast("float", event.get("x", 0.0)), width))
    y = float(map_point(cast("float", event.get("y", 0.0)), height))
    mapped: dict[str, object]
    if kind == "move":
        mapped = {"type": "move", "x": x, "y": y}
        if event.get("button") is not None:
            mapped["button"] = event.get("button")
    elif kind in {"down", "up"}:
        mapped = {
            "type": kind,
            "x": x,
            "y": y,
            "button": event.get("button"),
            "clickCount": _click_count(event),
        }
    elif kind == "wheel":
        mapped = {
            "type": "scroll",
            "x": x,
            "y": y,
            "dx": cast("float", event.get("dx", 0.0)),
            "dy": cast("float", event.get("dy", 0.0)),
        }
    elif kind == "key":
        mapped = {
            "type": "key",
            "key": cast("str", event["key"]),
            "mods": list(_mod_names(event)),
        }
    else:
        mapped = {"type": "text", "text": cast("str", event["text"])}
    await dispatch_input(session, mapped)


def _utf16_chunks(text: str, max_units: int = MAC_UNICODE_CHUNK) -> list[list[int]]:
    """Split text into UTF-16 code-unit chunks without splitting surrogate pairs."""
    chunks: list[list[int]] = []
    current: list[int] = []
    for char in text:
        units = [
            int.from_bytes(pair, "little")
            for pair in (
                char.encode("utf-16-le")[i : i + 2]
                for i in range(0, len(char.encode("utf-16-le")), 2)
            )
        ]
        if current and len(current) + len(units) > max_units:
            chunks.append(current)
            current = []
        current.extend(units)
    if current:
        chunks.append(current)
    return chunks


def _inject_macos(
    event: dict[str, object],
    x: float,
    y: float,
    width: int,
    height: int,
    layout: Layout | None = None,
) -> None:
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
    cg.CGEventSetFlags.restype = None
    cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    cg.CGEventSetIntegerValueField.restype = None
    cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
    cg.CGEventKeyboardSetUnicodeString.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_uint16),
    ]

    point = CGPoint(map_point(x, width), map_point(y, height))
    kind = cast("str", event["t"])
    mods = _mod_names(event)
    flags = _mac_flags(mods)

    def post_mouse(phase: int, button: int, click_state: int | None = None) -> None:
        cg_event = cg.CGEventCreateMouseEvent(None, phase, point, button)
        if cg_event:
            if click_state is not None:
                # kCGMouseEventClickState = 1
                cg.CGEventSetIntegerValueField(cg_event, 1, click_state)
            cg.CGEventPost(0, cg_event)
            cg.CFRelease(cg_event)

    def post_unicode(text: str, event_flags: int, keycode: int = 0) -> None:
        for chunk in _utf16_chunks(text):
            if not chunk:
                continue
            units = (ctypes.c_uint16 * len(chunk))(*chunk)
            down = cg.CGEventCreateKeyboardEvent(None, keycode, True)
            up = cg.CGEventCreateKeyboardEvent(None, keycode, False)
            if down and up:
                cg.CGEventKeyboardSetUnicodeString(down, len(chunk), units)
                cg.CGEventKeyboardSetUnicodeString(up, len(chunk), units)
                if event_flags:
                    cg.CGEventSetFlags(down, event_flags)
                    cg.CGEventSetFlags(up, event_flags)
                cg.CGEventPost(0, down)
                cg.CGEventPost(0, up)
                cg.CFRelease(down)
                cg.CFRelease(up)

    if kind == "move":
        raw_button = event.get("button")
        if raw_button is None:
            post_mouse(5, 0)
        else:
            button, _, _ = _mac_button(raw_button)
            drag_phase = {0: 6, 1: 7}.get(button, 27)
            post_mouse(drag_phase, button)
    elif kind in {"down", "up"}:
        button, down_phase, up_phase = _mac_button(event.get("button"))
        post_mouse(
            down_phase if kind == "down" else up_phase,
            button,
            _click_count(event),
        )
    elif kind == "wheel":
        # The contract follows the DOM: positive is down/right. CGEvent wheels are the opposite.
        dx = -round(cast("float", event.get("dx", 0.0)))
        dy = -round(cast("float", event.get("dy", 0.0)))
        scroll = None
        try:
            scroll2 = cg.CGEventCreateScrollWheelEvent2
        except AttributeError:
            scroll2 = None
        if scroll2 is not None:
            scroll2.restype = ctypes.c_void_p
            scroll2.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.c_int32,
            ]
            # kCGScrollEventUnitPixel = 0; dx/dy are pixels in the input contract.
            scroll = scroll2(None, 0, 2, dy, dx, 0)
        else:
            cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
            cg.CGEventCreateScrollWheelEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_int32,
            ]
            scroll = cg.CGEventCreateScrollWheelEvent(None, 0, 1, dy)
        if scroll:
            cg.CGEventPost(0, scroll)
            cg.CFRelease(scroll)
    elif kind in {"text", "paste"}:
        post_unicode(cast("str", event.get("text", "")), flags)
    elif kind == "key":
        key = cast("str", event.get("key", ""))
        if _is_modifier_key(key):
            return
        shortcut = _is_mac_shortcut(event)
        resolved = _mac_keycode(key, layout or {}, shortcut=shortcut)
        if len(key) == 1 and key != " " and key.isprintable() and not shortcut:
            # The user's keyboard already made this character. The key only helps programs
            # that look at it, so the text stays right even when the layout is unknown.
            keycode, extra = resolved or (0, 0)
            post_unicode(key, extra, keycode)
        elif resolved is not None:
            keycode, extra = resolved
            event_flags = flags | extra
            for is_down in (True, False):
                cg_event = cg.CGEventCreateKeyboardEvent(None, keycode, is_down)
                if cg_event:
                    cg.CGEventSetFlags(cg_event, event_flags)
                    cg.CGEventPost(0, cg_event)
                    cg.CFRelease(cg_event)
        elif len(key) == 1 and key.isprintable():
            post_unicode(key, flags)


class _X11Key(NamedTuple):
    """The key and the modifiers that type one character on the active layout."""

    code: int
    shift: bool
    level3: bool


def _x11_keysym_char(sym: int) -> str | None:
    """The character a keysym types, or None for function keys and dead keys."""
    if sym in _X11_KEY_CHARS:
        return _X11_KEY_CHARS[sym]
    if 0x20 <= sym <= 0x7E or 0xA0 <= sym <= 0xFF:
        return chr(sym)
    if sym == _X11_EURO:
        return "€"
    if 0x01000100 <= sym <= 0x0110FFFF:
        return chr(sym - 0x01000000)
    charset = _X11_LEGACY_CHARSETS.get(sym >> 8)
    if charset is None or sym & 0xFF < 0xA0:
        return None
    with contextlib.suppress(UnicodeDecodeError):
        char = bytes([sym & 0xFF]).decode(charset)
        if char.isalpha():
            return char
    return None


def _x11_keymap(x11: ctypes.CDLL, display: int) -> dict[str, _X11Key]:
    """Every character the active layout can type, with the fewest modifiers for each.

    A keycode alone is not enough: ``XKeysymToKeycode`` also finds characters that need
    Shift or AltGr, and pressing only their key types a different character.
    """
    # XkbStateRec starts with: group, locked_group, two shorts, mods, base, latched, locked.
    state = (ctypes.c_ubyte * 32)()
    x11.XkbGetState(display, 0x100, state)
    active = (state[0] & 3) << 13 | state[9]
    has_shift = int(x11.XKeysymToKeycode(display, x11.XStringToKeysym(b"Shift_L"))) != 0
    level3_mask = 0
    if int(x11.XKeysymToKeycode(display, _X11_LEVEL3_SYM)) != 0:
        level3_mask = int(x11.XkbKeysymToModifiers(display, _X11_LEVEL3_SYM))
    combinations = [(False, False)]
    if has_shift:
        combinations.append((True, False))
    if level3_mask:
        combinations.append((False, True))
    if has_shift and level3_mask:
        combinations.append((True, True))
    first, last = ctypes.c_int(), ctypes.c_int()
    x11.XDisplayKeycodes(display, ctypes.byref(first), ctypes.byref(last))
    consumed, sym = ctypes.c_uint(), ctypes.c_ulong()
    keymap: dict[str, _X11Key] = {}
    for shift, level3 in combinations:
        mods = active | (_X11_SHIFT_MASK if shift else 0) | (level3_mask if level3 else 0)
        for code in range(first.value, last.value + 1):
            if not x11.XkbLookupKeySym(
                display, code, mods, ctypes.byref(consumed), ctypes.byref(sym)
            ):
                continue
            char = _x11_keysym_char(sym.value)
            if char is not None:
                keymap.setdefault(char, _X11Key(code, shift, level3))
    return keymap


def _x11_press(
    x11: ctypes.CDLL, xtst: ctypes.CDLL, display: int, key: _X11Key, held: Sequence[int] = ()
) -> None:
    """Type one key with the modifiers it needs, except those already ``held``."""
    codes: list[int] = []
    for needed, sym in (
        (key.shift, int(x11.XStringToKeysym(b"Shift_L"))),
        (key.level3, _X11_LEVEL3_SYM),
    ):
        if needed:
            code = int(x11.XKeysymToKeycode(display, sym))
            if code not in held:
                codes.append(code)
    for code in codes:
        xtst.XTestFakeKeyEvent(display, code, 1, 0)
    xtst.XTestFakeKeyEvent(display, key.code, 1, 0)
    xtst.XTestFakeKeyEvent(display, key.code, 0, 0)
    for code in reversed(codes):
        xtst.XTestFakeKeyEvent(display, code, 0, 0)


def _x11_event_key(
    x11: ctypes.CDLL, display: int, name: str, *, shortcut: bool
) -> tuple[_X11Key, bool]:
    """Resolve a key event; the flag says that ``name`` is a printed character."""
    known = _X11_KEY_NAMES.get(name.lower())
    if known is None and len(name) == 1:
        keymap = _x11_keymap(x11, display)
        found = keymap.get(name)
        if shortcut and name.isalpha():
            # Caps Lock, on either side, must not turn a shortcut into its Shift variant.
            found = keymap.get(name.lower(), found)
            found = None if found is None else found._replace(shift=False)
        if found is not None:
            return found, name != " "
        if not shortcut:
            raise ComputerError("unsupported_platform", "the X11 keymap cannot type that key")
        # Ctrl+C on a Cyrillic layout: the letter is on the user's other layout.
        sym = ord(name.lower()) if name.isascii() else 0
    else:
        sym = int(x11.XStringToKeysym((known or name).encode("utf-8")))
    code = int(x11.XKeysymToKeycode(display, sym)) if sym else 0
    if code == 0:
        raise ComputerError("unsupported_platform", "the X11 keymap cannot type that key")
    return _X11Key(code, False, False), False


_X11_BUTTONS: Final[dict[int, int]] = {0: 1, 1: 2, 2: 3, 3: 8, 4: 9}


def _x11_text_keys(x11: ctypes.CDLL, display: int, text: str) -> list[_X11Key]:
    """Resolve every character before sending any, so text is never silently dropped."""
    keymap = _x11_keymap(x11, display)
    keys: list[_X11Key] = []
    for char in text.replace("\r\n", "\n").replace("\r", "\n"):
        key = keymap.get(char)
        if key is None:
            raise ComputerError(
                "unsupported_platform",
                "the X11 keymap cannot type every character in this text",
            )
        keys.append(key)
    return keys


def _x11_libraries() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    """Load libX11 and libXtst with the argument types of every call used here."""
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
    x11.XDisplayKeycodes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
    x11.XkbKeysymToModifiers.restype = ctypes.c_uint
    x11.XkbKeysymToModifiers.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XkbLookupKeySym.restype = ctypes.c_int
    x11.XkbLookupKeySym.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_ulong),
    ]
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
    return x11, xtst


def _inject_x11(
    event: dict[str, object],
    x: float,
    y: float,
    width: int,
    height: int,
    session_id: str = "",
) -> None:
    """XTest fake input on Linux X11 / Xvfb (D4)."""
    x11, xtst = _x11_libraries()
    display = x11.XOpenDisplay(None)
    if not display:
        raise ComputerError("unsupported_platform", "could not open the X11 display")
    try:
        kind = cast("str", event["t"])
        px, py = map_point(x, width), map_point(y, height)
        if kind in {"move", "down", "up", "wheel"}:
            xtst.XTestFakeMotionEvent(display, -1, px, py, 0)
        if kind in {"down", "up"}:
            number = _X11_BUTTONS.get(_button_id(event.get("button")), 1)
            xtst.XTestFakeButtonEvent(display, number, 1 if kind == "down" else 0, 0)
        elif kind == "wheel":
            dx = cast("float", event.get("dx", 0.0))
            dy = cast("float", event.get("dy", 0.0))
            clicks_x = _x11_wheel_clicks(session_id, "x", dx)
            clicks_y = _x11_wheel_clicks(session_id, "y", dy)
            for button, clicks in (
                (7 if dx > 0 else 6, clicks_x),
                (5 if dy > 0 else 4, clicks_y),
            ):
                for _ in range(abs(clicks)):
                    xtst.XTestFakeButtonEvent(display, button, 1, 0)
                    xtst.XTestFakeButtonEvent(display, button, 0, 0)
        elif kind == "key":
            key = cast("str", event.get("key", ""))
            if _is_modifier_key(key):
                return
            mods = _mod_names(event)
            shortcut = any(name in _X11_MODS and name != "shift" for name in mods)
            pressed, printed = _x11_event_key(x11, display, key, shortcut=shortcut)
            if printed and not shortcut:
                # Shift made this character on the user's keyboard; this layout may differ.
                mods = []
            mod_codes: list[int] = []
            for name in mods:
                sym_name = _X11_MODS.get(name)
                if sym_name is None:
                    continue
                sym = int(x11.XStringToKeysym(sym_name.encode("utf-8")))
                code = int(x11.XKeysymToKeycode(display, sym))
                if code:
                    mod_codes.append(code)
                    xtst.XTestFakeKeyEvent(display, code, 1, 0)
            try:
                _x11_press(x11, xtst, display, pressed, mod_codes)
            finally:
                for code in reversed(mod_codes):
                    xtst.XTestFakeKeyEvent(display, code, 0, 0)
        elif kind in {"text", "paste"}:
            text = cast("str", event.get("text", ""))
            for item in _x11_text_keys(x11, display, text):
                _x11_press(x11, xtst, display, item)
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
    """Release mouse buttons this session holds, without logging any text."""
    clear_x11_wheel(session_id)
    buttons = _release_state(session_id)
    points = _held_points.pop(session_id, {})
    if not buttons:
        return
    token = _releasing.set(True)
    try:
        for button in buttons:
            x, y = points.get(button, (0.0, 0.0))
            try:
                await inject_input(
                    bot_id,
                    source,
                    {"t": "up", "x": x, "y": y, "button": button},
                    width,
                    height,
                )
            except Exception:  # noqa: BLE001 — one failed button must not skip the rest
                logger.warning("releasing held screen button failed")
    finally:
        _releasing.reset(token)


def remember_held(session_id: str, event: dict[str, object]) -> bool:
    """Record the press before injection; return whether this event newly held the button."""
    kind = cast("str", event["t"])
    if kind == "down":
        button = str(_button_id(event.get("button", 0)))
        already = button in _held.get(session_id, set())
        _remember(session_id, button)
        _held_points.setdefault(session_id, {})[button] = (
            cast("float", event.get("x", 0.0)),
            cast("float", event.get("y", 0.0)),
        )
        return not already
    if kind == "move":
        held_buttons = _held.get(session_id)
        if held_buttons:
            point = (
                cast("float", event.get("x", 0.0)),
                cast("float", event.get("y", 0.0)),
            )
            points = _held_points.setdefault(session_id, {})
            for button in held_buttons:
                points[button] = point
    return False


def forget_held(session_id: str, event: dict[str, object]) -> None:
    """Roll back a press whose injection failed before the button was previously held."""
    if cast("str", event["t"]) != "down":
        return
    button = str(_button_id(event.get("button", 0)))
    held = _held.get(session_id)
    if held is not None:
        held.discard(button)
        if not held:
            _held.pop(session_id, None)
    points = _held_points.get(session_id)
    if points is not None:
        points.pop(button, None)
        if not points:
            _held_points.pop(session_id, None)


def mark_held_for_release(session_id: str, event: dict[str, object]) -> None:
    kind = cast("str", event["t"])
    if kind == "up":
        button = str(_button_id(event.get("button", 0)))
        _held.get(session_id, set()).discard(button)
        _held_points.get(session_id, {}).pop(button, None)
