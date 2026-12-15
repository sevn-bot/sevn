"""Fake ``cua-driver mcp`` stdio server (plan 0060 W1, convention 12).

Mirrors the shape of the real Cua Driver tools the host relies on: window
listing, ``get_window_state`` (structured ``elements`` with ``element_token``),
element actions with ``delivery_mode``, ``kill_app`` and ``bring_to_front``.
Every call is appended to ``$FAKE_CUA_STATE/tools.jsonl`` so tests can prove
whether a call reached the driver. ``$FAKE_CUA_STATE/config.json`` may override
``windows`` and ``elements``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

server = MCPServer("cua-driver")

_SNAPSHOT = "s0000beef"

DEFAULT_WINDOWS: list[dict[str, Any]] = [
    {
        "window_id": 11,
        "pid": 501,
        "app_name": "xterm",
        "title": "xterm",
        "x11_window_id": 4194307,
        "is_on_screen": True,
    },
    {
        "window_id": 12,
        "pid": 502,
        "app_name": "TextEdit",
        "title": "Untitled",
        "x11_window_id": 4194400,
        "is_on_screen": True,
    },
]

DEFAULT_ELEMENTS: list[dict[str, Any]] = [
    {"element_index": 1, "role": "AXTextArea", "label": "Body", "value": ""},
    {"element_index": 2, "role": "AXTextField", "label": "Username", "value": ""},
    {"element_index": 3, "role": "AXSecureTextField", "label": "Password", "value": ""},
    {"element_index": 4, "role": "AXButton", "label": "Sign in", "actions": ["AXPress"]},
]


def _state() -> Path:
    return Path(os.environ["FAKE_CUA_STATE"])


def _config() -> dict[str, Any]:
    path = _state() / "config.json"
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _log(tool: str, args: dict[str, Any]) -> None:
    with (_state() / "tools.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": tool, "args": args}) + "\n")


def _token(index: int) -> str:
    return f"{_SNAPSHOT}:{index}"


@server.tool()
def list_windows(pid: int | None = None, on_screen_only: bool = False) -> dict[str, Any]:
    """List top-level windows with window_id, pid, app_name, title."""
    _log("list_windows", {"pid": pid, "on_screen_only": on_screen_only})
    windows = list(_config().get("windows", DEFAULT_WINDOWS))
    if pid is not None:
        windows = [item for item in windows if item.get("pid") == pid]
    return {"windows": windows}


@server.tool()
def get_window_state(pid: int, window_id: int) -> dict[str, Any]:
    """Snapshot one window: structured elements with element tokens, plus markdown."""
    _log("get_window_state", {"pid": pid, "window_id": window_id})
    windows = list(_config().get("windows", DEFAULT_WINDOWS))
    match = next((item for item in windows if item.get("window_id") == window_id), None)
    elements = [
        {**item, "element_token": _token(int(item["element_index"]))}
        for item in _config().get("elements", DEFAULT_ELEMENTS)
    ]
    lines = [
        f"- [element_index {item['element_index']}] {item['role']} {item.get('label', '')}"
        for item in elements
    ]
    return {
        "snapshot_id": _SNAPSHOT,
        "app_name": (match or {}).get("app_name", "unknown"),
        "window_title": (match or {}).get("title", ""),
        "pid": pid,
        "window_id": window_id,
        "elements": elements,
        "tree_markdown": "\n".join(lines),
    }


@server.tool()
def click(
    pid: int,
    window_id: int | None = None,
    element_token: str | None = None,
    x: float | None = None,
    y: float | None = None,
    delivery_mode: str = "background",
) -> dict[str, Any]:
    """Click an element (element_token) or window pixel (x, y)."""
    _log(
        "click",
        {
            "pid": pid,
            "window_id": window_id,
            "element_token": element_token,
            "x": x,
            "y": y,
            "delivery_mode": delivery_mode,
        },
    )
    return {"ok": True, "effect": "confirmed"}


@server.tool()
def type_text(
    pid: int,
    text: str,
    window_id: int | None = None,
    element_token: str | None = None,
    delivery_mode: str = "background",
) -> dict[str, Any]:
    """Insert text into the focused element or the element named by element_token."""
    _log(
        "type_text",
        {
            "pid": pid,
            "text": text,
            "window_id": window_id,
            "element_token": element_token,
            "delivery_mode": delivery_mode,
        },
    )
    return {"ok": True, "effect": "confirmed"}


@server.tool()
def press_key(pid: int, key: str, window_id: int | None = None) -> dict[str, Any]:
    """Press and release one key."""
    _log("press_key", {"pid": pid, "key": key, "window_id": window_id})
    return {"ok": True}


@server.tool()
def bring_to_front(pid: int) -> dict[str, Any]:
    """Activate an app and leave it in the foreground."""
    _log("bring_to_front", {"pid": pid})
    return {"ok": True}


@server.tool()
def kill_app(pid: int) -> dict[str, Any]:
    """Force-terminate a process by pid."""
    _log("kill_app", {"pid": pid})
    return {"ok": True}


@server.tool()
def check_permissions() -> dict[str, Any]:
    """Report Accessibility and Screen Recording status."""
    _log("check_permissions", {})
    granted = _config().get("doctor", "ok") != "permission_denied"
    return {"accessibility": granted, "screen_recording": granted}


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
