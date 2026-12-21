"""Fake ``cua-driver mcp`` stdio server (plan 0060 W1, convention 12).

Answers in the shapes of the pinned driver (0.73.7, read from its source in W4.R):

- every result has prose ``content`` for people and the data in ``structuredContent``;
- a window row has ``window_id`` (the X id on X11) and no field that says X11 or Wayland.
  Native Wayland windows are listed only with ``CUA_DRIVER_RS_ENABLE_WAYLAND`` opted in;
- ``get_window_state`` leaves ``elements`` out unless ``tree_format`` is ``elements`` or
  ``both``, and adds a screenshot unless ``include_screenshot`` is false;
- macOS marks a password field as an ``AXTextField`` with a ``subrole``.

Every call is appended to ``$FAKE_CUA_STATE/tools.jsonl``, so a test can prove whether a
call reached the driver. ``$FAKE_CUA_STATE/config.json`` may set ``windows``,
``native_windows``, ``elements``, ``fail`` (tool names that answer with an error), and
``view: "0.34"`` for the older driver that has no ``tree_format`` and always sends
``elements``.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent

server = MCPServer("cua-driver")

_SNAPSHOT = "s0000beef"
_PIXEL = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
    )
).decode("ascii")


def _window(window_id: int, pid: int, app: str, title: str, z_index: int) -> dict[str, Any]:
    return {
        "window_id": window_id,
        "pid": pid,
        "app_name": app,
        "title": title,
        "bounds": {"x": 0, "y": 0, "width": 640, "height": 480},
        "is_on_screen": True,
        "z_index": z_index,
    }


DEFAULT_WINDOWS: list[dict[str, Any]] = [
    _window(11, 501, "xterm", "xterm", 0),
    _window(12, 502, "TextEdit", "Untitled", 1),
]

DEFAULT_ELEMENTS: list[dict[str, Any]] = [
    {"element_index": 1, "role": "AXTextArea", "label": "Body"},
    {"element_index": 2, "role": "AXTextField", "label": "Username"},
    {
        "element_index": 3,
        "role": "AXTextField",
        "subrole": "AXSecureTextField",
        "label": "Password",
    },
    {"element_index": 4, "role": "AXButton", "label": "Sign in", "actions": ["press"]},
    {"element_index": 5, "role": "AXButton", "label": "Delete account", "actions": ["press"]},
]


def _state() -> Path:
    return Path(os.environ["FAKE_CUA_STATE"])


def _config() -> dict[str, Any]:
    path = _state() / "config.json"
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _answer(tool: str, args: dict[str, Any], text: str, data: dict[str, Any]) -> CallToolResult:
    """Log the call, then answer as the driver does."""
    with (_state() / "tools.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": tool, "args": args}) + "\n")
    if tool in _config().get("fail", []):
        failure = str(_config().get("fail_text") or f"{tool} failed: no such target")
        return CallToolResult(content=[TextContent(type="text", text=failure)], is_error=True)
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)


def _opted_in_to_wayland() -> bool:
    value = os.environ.get("CUA_DRIVER_RS_ENABLE_WAYLAND", "").strip().lower()
    return value not in ("", "0", "false") and "WAYLAND_DISPLAY" in os.environ


def _windows() -> list[dict[str, Any]]:
    config = _config()
    windows = list(config.get("windows", DEFAULT_WINDOWS))
    if _opted_in_to_wayland():
        windows += config.get("native_windows", [])
    return windows


@server.tool()
def list_windows(pid: int | None = None, on_screen_only: bool = False) -> CallToolResult:
    """List top-level windows with window_id, pid, app_name, title."""
    windows = [item for item in _windows() if pid is None or item.get("pid") == pid]
    lines = [f"Found {len(windows)} windows:"]
    lines += [f'  window_id={w["window_id"]} pid={w["pid"]} "{w["title"]}"' for w in windows]
    args = {"pid": pid, "on_screen_only": on_screen_only}
    return _answer("list_windows", args, "\n".join(lines), {"windows": windows})


def _snapshot(
    args: dict[str, Any], *, tree_format: str, include_tree: bool, include_screenshot: bool
) -> CallToolResult:
    pid, window_id = args["pid"], args["window_id"]
    window = next((item for item in _windows() if item.get("window_id") == window_id), {})
    data: dict[str, Any] = {
        "snapshot_id": _SNAPSHOT,
        "app_name": window.get("app_name", "unknown"),
        "window_title": window.get("title", ""),
        "pid": pid,
        "window_id": window_id,
    }
    text = f"window_id={window_id} pid={pid} snapshot_id={_SNAPSHOT}"
    if include_tree:
        elements = [
            {**item, "element_token": f"{_SNAPSHOT}:{item['element_index']}"}
            for item in _config().get("elements", DEFAULT_ELEMENTS)
        ]
        rows = [f'- [{e["element_index"]}] {e["role"]} "{e.get("label", "")}"' for e in elements]
        data["tree_format"] = tree_format
        if tree_format != "markdown":
            data["elements"] = elements
        if tree_format != "elements":
            data["tree_markdown"] = "\n".join(rows)
            text = "\n".join([text, *rows])
    answer = _answer("get_window_state", args, text, data)
    if include_screenshot and not answer.is_error:
        answer.content.append(ImageContent(type="image", data=_PIXEL, mime_type="image/png"))
    return answer


def get_window_state(
    pid: int,
    window_id: int,
    tree_format: str = "markdown",
    include_accessibility_tree: bool = True,
    include_screenshot: bool = True,
    full_output: bool = False,
) -> CallToolResult:
    """Snapshot a window: the accessibility tree plus a screenshot."""
    args = {
        "pid": pid,
        "window_id": window_id,
        "tree_format": tree_format,
        "include_accessibility_tree": include_accessibility_tree,
        "include_screenshot": include_screenshot,
    }
    return _snapshot(
        args,
        tree_format="both" if full_output else tree_format,
        include_tree=include_accessibility_tree,
        include_screenshot=include_screenshot,
    )


def get_window_state_0_34(
    pid: int,
    window_id: int,
    include_accessibility_tree: bool = True,
    include_screenshot: bool = True,
) -> CallToolResult:
    """Walk a running app's AX tree and return both elements and a Markdown rendering."""
    args = {"pid": pid, "window_id": window_id, "include_screenshot": include_screenshot}
    return _snapshot(
        args,
        tree_format="both",
        include_tree=include_accessibility_tree,
        include_screenshot=include_screenshot,
    )


@server.tool()
def click(
    pid: int,
    window_id: int | None = None,
    element_token: str | None = None,
    x: float | None = None,
    y: float | None = None,
    delivery_mode: str = "background",
) -> CallToolResult:
    """Click an element (element_token) or window pixel (x, y)."""
    args = {
        "pid": pid,
        "window_id": window_id,
        "element_token": element_token,
        "x": x,
        "y": y,
        "delivery_mode": delivery_mode,
    }
    return _answer("click", args, "Clicked.", {"effect": "confirmed"})


@server.tool()
def type_text(
    pid: int,
    text: str,
    window_id: int | None = None,
    element_token: str | None = None,
    delivery_mode: str = "background",
) -> CallToolResult:
    """Insert text into the focused element or the element named by element_token."""
    args = {
        "pid": pid,
        "text": text,
        "window_id": window_id,
        "element_token": element_token,
        "delivery_mode": delivery_mode,
    }
    return _answer("type_text", args, "Typed.", {"effect": "confirmed"})


@server.tool()
def press_key(pid: int, key: str, window_id: int | None = None) -> CallToolResult:
    """Press and release one key."""
    args = {"pid": pid, "key": key, "window_id": window_id}
    return _answer("press_key", args, "Pressed.", {"effect": "confirmed"})


@server.tool()
def bring_to_front(pid: int) -> CallToolResult:
    """Activate an app and leave it in the foreground."""
    return _answer("bring_to_front", {"pid": pid}, "Activated.", {"effect": "confirmed"})


@server.tool()
def kill_app(pid: int) -> CallToolResult:
    """Force-terminate a process by pid."""
    return _answer("kill_app", {"pid": pid}, "Terminated.", {"pid": pid})


@server.tool()
def check_permissions(prompt: bool = False) -> CallToolResult:
    """Report TCC permission status for Accessibility and Screen Recording."""
    return _answer("check_permissions", {"prompt": prompt}, "Permissions.", permissions())


@server.tool()
def run_script(script: str) -> CallToolResult:
    """Run many actions in one call. sevn never offers this tool to a bot."""
    return _answer("run_script", {"script": script}, "Ran.", {"steps": 1})


@server.tool()
def clipboard_read(include_text: bool = False) -> CallToolResult:
    """Read the system clipboard. sevn never offers this tool to a bot."""
    return _answer("clipboard_read", {"include_text": include_text}, "Read.", {"text": "fixture"})


def permissions() -> dict[str, Any]:
    """The two macOS grants, as the driver's own identity holds them."""
    granted = bool(_config().get("granted", True))
    return {
        "accessibility": granted,
        "screen_recording": granted,
        "screen_recording_capturable": None,
        "source": {"attribution": "driver-daemon"},
    }


def main() -> None:
    view = get_window_state_0_34 if _config().get("view") == "0.34" else get_window_state
    server.tool(name="get_window_state")(view)
    server.run()


if __name__ == "__main__":
    main()
