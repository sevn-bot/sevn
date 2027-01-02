"""Wayland hosts: computer use is partial (plan 0060 D13, spec §2 and §8.3, W4).

On a Linux Wayland session (``XDG_SESSION_TYPE=wayland`` or ``WAYLAND_DISPLAY``)
cua-driver reaches X11 and XWayland windows only. The host reports
``computer_use`` plus ``computer_use:wayland=partial`` in ``welcome.caps``,
``sevn doctor`` reports ``wayland: partial``, the driver's own Wayland backend stays
off so it lists X11 and XWayland windows only, and the guidance sends bots to the
``browser.*`` tools.
Tests pick the platform through ``sevn.computer.caps.host_platform``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support.computer import (
    SEARCH,
    computer_bot,
    computer_toml,
    eventually,
    live_computer,
    run_turn,
)
from support.cua import FakeDriver, fake_driver
from support.memory import handshake, memory_host

WAYLAND = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1"}
X11 = {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}
_SESSION_VARS = ("XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY")
XWAYLAND_WINDOW = {
    "window_id": 4194307,
    "pid": 602,
    "app_name": "xterm",
    "title": "XWayland xterm",
    "bounds": {"x": 0, "y": 0, "width": 640, "height": 480},
    "is_on_screen": True,
    "z_index": None,
}
# The driver's Wayland backend gives a compositor's own id in the same field.
NATIVE_WINDOW = {
    **XWAYLAND_WINDOW,
    "window_id": 94367482913904,
    "pid": 601,
    "app_name": "org.gnome.Nautilus",
    "title": "Native Wayland Files",
}


def _session(monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], platform: str) -> None:
    for name in _SESSION_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: platform)


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(
        tmp_path / "driver", windows=[XWAYLAND_WINDOW], native_windows=[NATIVE_WINDOW]
    )
    yield fake
    fake.cleanup()


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"XDG_SESSION_TYPE": "wayland"}, True),
        ({"WAYLAND_DISPLAY": "wayland-1"}, True),
        (WAYLAND, True),
        (X11, False),
        ({"XDG_SESSION_TYPE": "tty"}, False),
        ({}, False),
    ],
)
def test_wayland_session_detection(environ: dict[str, str], expected: bool) -> None:
    from sevn.computer.caps import wayland_session

    assert wayland_session(environ) is expected


@pytest.mark.parametrize(
    ("enabled", "platform", "environ", "expected"),
    [
        (True, "linux", WAYLAND, ["computer_use", "computer_use:wayland=partial"]),
        (True, "linux", X11, ["computer_use"]),
        (True, "darwin", {"WAYLAND_DISPLAY": "wayland-1"}, ["computer_use"]),
        (False, "linux", WAYLAND, []),
        (False, "darwin", {}, []),
    ],
)
def test_computer_use_caps(
    enabled: bool, platform: str, environ: dict[str, str], expected: list[str]
) -> None:
    from sevn.computer.caps import computer_use_caps

    assert computer_use_caps(enabled=enabled, platform=platform, environ=environ) == expected


@pytest.mark.parametrize(
    ("environ", "enabled", "present", "partial"),
    [(WAYLAND, True, True, True), (X11, True, True, False), (WAYLAND, False, False, False)],
)
async def test_welcome_caps_report_wayland_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environ: dict[str, str],
    enabled: bool,
    present: bool,
    partial: bool,
) -> None:
    _session(monkeypatch, environ, "linux")
    extra = f"\n[computer_use]\nenabled = {'true' if enabled else 'false'}\n"
    async with memory_host(tmp_path, monkeypatch, config_extra=extra) as host:
        client, _session_obj = host.open()
        welcome = await handshake(client, host.token)
    assert welcome["t"] == "welcome"
    assert ("computer_use" in welcome["caps"]) is present
    assert ("computer_use:wayland=partial" in welcome["caps"]) is partial


def _doctor_body(home: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver) -> Any:
    from sevn.cli import app
    from support.botcore import arm_configured
    from typer.testing import CliRunner

    arm_configured(monkeypatch, home, computer_toml(driver))
    empty = home / "empty-bin"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(sys, "platform", "linux")
    for name in (
        "probe_platform",
        "probe_service",
        "probe_bubblewrap",
        "probe_display",
        "probe_portals",
        "probe_linger",
    ):
        monkeypatch.setattr(f"sevn.system.{name}", lambda *_a, **_k: "fixture")
    result = CliRunner().invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.mark.parametrize(("environ", "partial"), [(WAYLAND, True), (X11, False)])
def test_doctor_reports_wayland_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: FakeDriver,
    environ: dict[str, str],
    partial: bool,
) -> None:
    _session(monkeypatch, environ, "linux")
    report = _doctor_body(tmp_path / "home", monkeypatch, driver)["computer_use"]
    assert (report.get("wayland") == "partial") is partial


async def test_wayland_toolset_lists_only_x11_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """A user who opted in to the driver's Wayland backend does not opt sevn in.

    No field of a window row says X11 or Wayland, so the backend must stay off.
    """
    _session(monkeypatch, {**WAYLAND, "CUA_DRIVER_RS_ENABLE_WAYLAND": "1"}, "linux")
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH, ("list_windows", {})])
    [listed] = record.returned("list_windows")
    assert [window["title"] for window in listed["windows"]] == ["XWayland xterm"]


@pytest.mark.parametrize("environ", [WAYLAND, X11])
async def test_x11_windows_keep_their_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, environ: dict[str, str]
) -> None:
    """``window_id`` is the X id, and actions need it."""
    _session(monkeypatch, environ, "linux")
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH, ("list_windows", {})])
    [listed] = record.returned("list_windows")
    assert listed["windows"] == [XWAYLAND_WINDOW]


def test_wayland_guidance_points_to_browser_tools() -> None:
    from sevn.computer.toolset import guidance_text

    wayland = guidance_text(wayland=True)
    plain = guidance_text(wayland=False)
    assert "browser." in wayland
    assert "XWayland" in wayland
    assert "Wayland" not in plain
    assert plain.strip().splitlines()[0] in wayland


async def test_wayland_turn_carries_the_browser_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    from sevn.computer.toolset import guidance_text

    _session(monkeypatch, WAYLAND, "linux")
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH])
    hint = next(
        line
        for line in guidance_text(wayland=True).splitlines()
        if "browser." in line and line not in guidance_text(wayland=False)
    )
    assert hint in record.instructions()


@pytest.mark.live
@pytest.mark.session_bus
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gate omarchy-wayland is Linux")
async def test_live_omarchy_wayland_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate ``omarchy-wayland``: on Hyprland a bot sees the XWayland windows and no others."""
    if not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("not a Wayland session (WAYLAND_DISPLAY unset)")
    hyprctl = shutil.which("hyprctl")
    if hyprctl is None:
        pytest.skip("hyprctl not found: the gate runs on an Omarchy/Hyprland host")
    xterm_path = shutil.which("xterm")
    if not os.environ.get("DISPLAY") or xterm_path is None:
        pytest.skip("the gate needs XWayland (DISPLAY) and xterm")
    from sevn.computer.caps import host_caps

    # Even where the user runs the driver with its Wayland backend on.
    monkeypatch.setenv("CUA_DRIVER_RS_ENABLE_WAYLAND", "1")
    title = f"sevn-wayland-{secrets.token_hex(4)}"
    xterm = await asyncio.create_subprocess_exec(xterm_path, "-title", title, "-e", "sleep", "60")
    try:
        async with live_computer(tmp_path / "home", monkeypatch) as call:
            assert host_caps() == ["computer_use", "computer_use:wayland=partial"]

            async def listed() -> list[dict[str, Any]] | None:
                rows = (await call("list_windows", {}))["windows"]
                return rows if any(title in str(row["title"]) for row in rows) else None

            windows = await eventually(listed)
            assert windows, "cua-driver does not list the XWayland xterm"
            clients = await asyncio.to_thread(
                subprocess.run, [hyprctl, "clients", "-j"], capture_output=True, check=True
            )
            native = [item for item in json.loads(clients.stdout) if not item["xwayland"]]
            if not native:
                pytest.skip("open a native Wayland window (a terminal): the gate compares with it")
            # Hyprland's own window id is an address; the X11 route never gives one.
            addresses = {int(item["address"], 16) for item in native}
            assert addresses.isdisjoint(row["window_id"] for row in windows)
            titles = {item["title"] for item in native if item["title"]}
            assert titles.isdisjoint(row["title"] for row in windows)
            xterm_row = next(row for row in windows if title in str(row["title"]))
            target = {"pid": xterm_row["pid"] or xterm.pid, "window_id": xterm_row["window_id"]}
            state = await call("get_window_state", target)
            assert state["window_id"] == xterm_row["window_id"]
    finally:
        xterm.terminate()
        await asyncio.wait_for(xterm.wait(), timeout=10)
