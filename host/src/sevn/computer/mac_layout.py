"""Which key types which character on the active macOS keyboard layout (plan 0075 D4).

The lookup runs in a short-lived process: a process without a macOS run loop keeps seeing
the layout it started with, and the keyboard services may abort a process that calls them
away from its main thread. Run as a script, this file prints the layout as JSON.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import sys
import time
from collections.abc import Mapping
from typing import Final, NamedTuple, cast

_FRAMEWORKS: Final = "/System/Library/Frameworks"
#: Typing sends the character itself, so an older layout only changes the key reported with it.
TYPING_MAX_AGE: Final = 5.0
#: A shortcut depends on the key. This is shorter than switching layouts takes, and still
#: spares a held shortcut from one lookup per repeat.
SHORTCUT_MAX_AGE: Final = 0.25
_TIMEOUT_SECONDS: Final = 2.0
#: Virtual key codes above this are the keypad and function keys.
_LAST_KEYCODE: Final = 50
_SHIFT_STATE: Final = 2
_ANSI_KEYBOARD: Final = 40
_UTF8: Final = 0x08000100


class MacKey(NamedTuple):
    code: int
    shift: bool


Layout = Mapping[str, MacKey]

_cached: tuple[float, Layout] | None = None


async def active_layout(max_age: float) -> Layout:
    """Characters of the active layout and their keys; empty when it cannot be read.

    A layout read up to ``max_age`` seconds ago is reused.
    """
    global _cached
    now = time.monotonic()
    if _cached is None or now - _cached[0] >= max_age:
        _cached = (now, await _read_in_process())
    return _cached[1]


async def _read_in_process() -> Layout:
    if sys.platform != "darwin":
        return {}
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            __file__,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"HOME": os.environ.get("HOME", "/")},
        )
    except OSError:
        return {}
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _TIMEOUT_SECONDS)
        raw = cast("dict[str, tuple[int, bool]]", json.loads(output))
    except (TimeoutError, ValueError):
        return {}
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return {char: MacKey(int(code), bool(shift)) for char, (code, shift) in raw.items()}


def read_layout(layout_id: str | None = None) -> dict[str, MacKey]:
    """Read the active layout, or an installed one such as ``com.apple.keylayout.French``."""
    carbon = ctypes.CDLL(f"{_FRAMEWORKS}/Carbon.framework/Carbon")
    core = ctypes.CDLL(f"{_FRAMEWORKS}/CoreFoundation.framework/CoreFoundation")
    pointer = ctypes.c_void_p
    carbon.TISGetInputSourceProperty.restype = pointer
    carbon.TISGetInputSourceProperty.argtypes = [pointer, pointer]
    core.CFDataGetBytePtr.restype = pointer
    core.CFDataGetBytePtr.argtypes = [pointer]
    carbon.UCKeyTranslate.argtypes = [
        pointer,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_uint16),
    ]
    source = _installed_source(carbon, core, layout_id) if layout_id else _active_source(carbon)
    data = source and carbon.TISGetInputSourceProperty(
        source, pointer.in_dll(carbon, "kTISPropertyUnicodeKeyLayoutData")
    )
    if not data:
        return {}
    layout = core.CFDataGetBytePtr(data)
    keys: dict[str, MacKey] = {}
    for state in (0, _SHIFT_STATE):
        for code in range(_LAST_KEYCODE + 1):
            dead = ctypes.c_uint32(0)
            length = ctypes.c_ulong(0)
            units = (ctypes.c_uint16 * 4)()
            carbon.UCKeyTranslate(
                layout,
                code,
                0,
                state,
                _ANSI_KEYBOARD,
                0,
                ctypes.byref(dead),
                len(units),
                ctypes.byref(length),
                units,
            )
            # A dead key types nothing by itself, so it has no character here.
            char = bytes(units)[: length.value * 2].decode("utf-16-le", "ignore")
            if len(char) == 1 and char.isprintable():
                keys.setdefault(char, MacKey(code, state != 0))
    return keys


def _active_source(carbon: ctypes.CDLL) -> int | None:
    copy = carbon.TISCopyCurrentKeyboardLayoutInputSource
    copy.restype = ctypes.c_void_p
    return cast("int | None", copy())


def _installed_source(carbon: ctypes.CDLL, core: ctypes.CDLL, layout_id: str) -> int | None:
    pointer = ctypes.c_void_p
    core.CFStringCreateWithCString.restype = pointer
    core.CFStringCreateWithCString.argtypes = [pointer, ctypes.c_char_p, ctypes.c_uint32]
    core.CFDictionaryCreate.restype = pointer
    core.CFDictionaryCreate.argtypes = [pointer, pointer, pointer, ctypes.c_long, pointer, pointer]
    core.CFArrayGetCount.restype = ctypes.c_long
    core.CFArrayGetCount.argtypes = [pointer]
    core.CFArrayGetValueAtIndex.restype = pointer
    core.CFArrayGetValueAtIndex.argtypes = [pointer, ctypes.c_long]
    carbon.TISCreateInputSourceList.restype = pointer
    carbon.TISCreateInputSourceList.argtypes = [pointer, ctypes.c_bool]
    names = (pointer * 1)(pointer.in_dll(carbon, "kTISPropertyInputSourceID"))
    values = (pointer * 1)(core.CFStringCreateWithCString(None, layout_id.encode(), _UTF8))
    wanted = core.CFDictionaryCreate(None, names, values, 1, None, None)
    found = carbon.TISCreateInputSourceList(wanted, True)
    if not found or core.CFArrayGetCount(found) == 0:
        return None
    return cast("int | None", core.CFArrayGetValueAtIndex(found, 0))


if __name__ == "__main__":
    json.dump(read_layout(*sys.argv[1:2]), sys.stdout)
