"""Which computer actions ask first (plan 0060 D11). The rules, without a driver."""

from __future__ import annotations

from typing import Any

import pytest

ELEMENTS = [
    {"element_token": "s1:1", "role": "AXTextField", "label": "Name"},
    {"element_token": "s1:2", "role": "AXTextField", "subrole": "AXSecureTextField"},
    {"element_token": "s1:3", "role": "entry", "label": "Passphrase"},
    {"element_token": "s1:4", "role": "AXButton", "label": "Delete"},
    {"element_token": "s1:5", "role": "AXButton", "label": "Forgot password?"},
    {"element_token": "s1:6", "role": "AXButton", "label": "Paste"},
]


def _memory() -> Any:
    from sevn.computer.policy import ScreenMemory

    memory = ScreenMemory()
    memory.learn({"window_id": 12}, {"elements": ELEMENTS})
    memory.learn({}, {"apps": [{"name": "Firefox"}]})
    return memory


@pytest.mark.parametrize(
    ("tool", "args", "reason"),
    [
        ("type_text", {"text": "x", "element_token": "s1:1"}, None),
        ("type_text", {"text": "x", "element_token": "s1:2"}, "password field"),
        ("set_value", {"value": "x", "element_token": "s1:3"}, "password field"),
        ("type_text", {"text": "x"}, "cannot identify"),
        ("type_text", {"text": "x", "element_token": "s9:1"}, "cannot identify"),
        ("press_key", {"key": "a", "element_token": "s1:2"}, "password field"),
        ("press_key", {"key": "return"}, None),
        ("hotkey", {"keys": ["shift", "a"], "element_token": "s1:2"}, "password field"),
        ("hotkey", {"keys": ["cmd", "v"], "element_token": "s1:2"}, "password field"),
        ("hotkey", {"keys": ["cmd", "v"], "element_token": "s1:1"}, "host clipboard"),
        ("hotkey", {"keys": ["cmd", "v"], "element_token": "s9:9"}, "cannot identify"),
        ("press_key", {"key": "cmd+v", "element_token": "s9:9"}, "cannot identify"),
        ("hotkey", {"keys": ["shift", "insert"], "element_token": "s1:2"}, "password field"),
        ("press_key", {"key": "shift+insert", "element_token": "s9:9"}, "cannot identify"),
        ("press_key", {"key": "insert", "element_token": "s1:1"}, None),
        ("invoke_menu", {"path": ["Edit", "Paste"]}, "host clipboard"),
        ("invoke_menu", {"path": ["Edit", "Paste and Match Style"]}, "host clipboard"),
        ("click", {"element_token": "s1:6"}, "host clipboard"),
        ("right_click", {"element_token": "s1:6"}, "host clipboard"),
        ("hotkey", {"keys": ["cmd", "c"]}, None),
        ("hotkey", {"keys": ["cmd", "q"]}, "quits"),
        ("press_key", {"key": "cmd+q"}, "quits"),
        ("hotkey", {"keys": ["alt", "f4"]}, "quits"),
        ("hotkey", {"keys": ["cmd", "delete"]}, "deletes"),
        ("click", {"element_token": "s1:4"}, "deletes"),
        ("click", {"element_token": "s1:5"}, None),
        ("invoke_menu", {"path": ["File", "Move to Trash"]}, "deletes"),
        ("invoke_menu", {"path": ["TextEdit", "Quit TextEdit"]}, "quits"),
        ("invoke_menu", {"path": ["Edit", "Copy"]}, None),
        ("kill_app", {"pid": 1}, "quits"),
        ("bring_to_front", {"pid": 1}, "foreground"),
        ("click", {"element_token": "s1:5", "delivery_mode": "foreground"}, "foreground"),
        ("click", {"scope": "desktop", "x": 1, "y": 2}, "foreground"),
    ],
)
def test_risky_actions_ask(tool: str, args: dict[str, Any], reason: str | None) -> None:
    from sevn.computer.policy import risk

    found = risk(tool, args, _memory())
    if reason is None:
        assert found is None
    else:
        assert found is not None
        assert reason in found


def test_linux_launch_asks_for_a_name_the_driver_would_run_as_a_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.computer.policy import risk

    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: "linux")
    assert risk("launch_app", {"name": "sh -c id"}, _memory()) is not None
    assert risk("launch_app", {"name": "firefox"}, _memory()) is None


def test_arguments_that_write_files_or_run_commands_never_reach_the_driver() -> None:
    from sevn.computer.policy import shape_args

    accepted = frozenset({"pid", "window_id", "include_screenshot", "tree_format"})
    snapshot = {
        "pid": 1,
        "window_id": 2,
        "screenshot_out_file": "~/x.png",
        "since": "latest",
        "not_in_schema": True,
    }
    assert shape_args("get_window_state", snapshot, accepted) == {
        "pid": 1,
        "window_id": 2,
        "tree_format": "both",
        "include_screenshot": False,
    }
    launch = {"name": "a", "launch_path": "sh", "path": "x", "additional_arguments": ["-c"]}
    assert shape_args("launch_app", launch, frozenset({"name"})) == {"name": "a"}
    assert shape_args("launch_app", launch, frozenset()) == {}


def test_window_list_of_the_pinned_driver_is_kept_whole() -> None:
    """Its rows have no X11 field, on Wayland hosts either; the driver's environment filters."""
    from sevn.computer.toolset import x11_windows

    payload = {"windows": [{"window_id": 4194307, "pid": 602, "title": "xterm"}]}
    assert x11_windows(payload) == payload
