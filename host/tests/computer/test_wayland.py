"""Wayland hosts: computer use is partial (plan 0060 D13, spec §2 and §8.3, W4).

On a Linux Wayland session (``XDG_SESSION_TYPE=wayland`` or ``WAYLAND_DISPLAY``)
cua-driver reaches X11 and XWayland windows only. The host reports
``computer_use`` plus ``computer_use:wayland=partial`` in ``welcome.caps``,
``sevn doctor`` reports ``wayland: partial``, the cua toolset drops windows
without an X11 id, and the guidance sends bots to the ``browser.*`` tools.
Tests pick the platform through ``sevn.computer.caps.host_platform``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support.computer import SEARCH, computer_bot, computer_toml, run_turn
from support.cua import FakeDriver, fake_driver
from support.memory import handshake, memory_host

WAYLAND = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1"}
X11 = {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}
_SESSION_VARS = ("XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY")
NATIVE_WINDOW = {
    "window_id": 21,
    "pid": 601,
    "app_name": "org.gnome.Nautilus",
    "title": "Native Wayland Files",
    "x11_window_id": None,
    "is_on_screen": True,
}
XWAYLAND_WINDOW = {
    "window_id": 22,
    "pid": 602,
    "app_name": "xterm",
    "title": "XWayland xterm",
    "x11_window_id": 4194307,
    "is_on_screen": True,
}


def _session(monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], platform: str) -> None:
    for name in _SESSION_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: platform)


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver", windows=[XWAYLAND_WINDOW, NATIVE_WINDOW])
    yield fake
    fake.cleanup()


@pytest.mark.xfail(strict=False, reason="green after W4")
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


@pytest.mark.xfail(strict=False, reason="green after W4")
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


@pytest.mark.xfail(strict=False, reason="green after W4")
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


@pytest.mark.xfail(strict=False, reason="green after W4")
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


@pytest.mark.xfail(strict=False, reason="green after W4")
async def test_wayland_toolset_drops_windows_without_x11_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    _session(monkeypatch, WAYLAND, "linux")
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH, ("list_windows", {})])
    [listed] = record.returned("list_windows")
    text = json.dumps(listed, default=str)
    assert "XWayland xterm" in text
    assert "Native Wayland Files" not in text


@pytest.mark.xfail(strict=False, reason="green after W4")
async def test_x11_session_keeps_every_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    _session(monkeypatch, X11, "linux")
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH, ("list_windows", {})])
    [listed] = record.returned("list_windows")
    text = json.dumps(listed, default=str)
    assert "XWayland xterm" in text
    assert "Native Wayland Files" in text


@pytest.mark.xfail(strict=False, reason="green after W4")
def test_x11_windows_filter() -> None:
    from sevn.computer.toolset import x11_windows

    payload = {"windows": [XWAYLAND_WINDOW, NATIVE_WINDOW], "current_space_id": 1}
    filtered = x11_windows(payload)
    assert [item["window_id"] for item in filtered["windows"]] == [22]
    assert filtered["current_space_id"] == 1
    assert payload["windows"] == [XWAYLAND_WINDOW, NATIVE_WINDOW], "input left unchanged"


@pytest.mark.xfail(strict=False, reason="green after W4")
def test_wayland_guidance_points_to_browser_tools() -> None:
    from sevn.computer.toolset import guidance_text

    wayland = guidance_text(wayland=True)
    plain = guidance_text(wayland=False)
    assert "browser." in wayland
    assert "XWayland" in wayland
    assert "Wayland" not in plain
    assert plain.strip().splitlines()[0] in wayland


@pytest.mark.xfail(strict=False, reason="green after W4")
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
@pytest.mark.xfail(strict=False, reason="green after W4")
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gate omarchy-wayland is Linux")
async def test_live_omarchy_wayland_partial(tmp_path: Path) -> None:
    """Gate ``omarchy-wayland``: real driver on Hyprland; only XWayland clients survive."""
    session = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session != "wayland" and not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("not a Wayland session (XDG_SESSION_TYPE / WAYLAND_DISPLAY unset)")
    hyprctl = shutil.which("hyprctl")
    if hyprctl is None:
        pytest.skip("hyprctl not found: the gate runs on an Omarchy/Hyprland host")
    configured = os.environ.get("SEVN_CUA_PATH") or shutil.which("cua-driver")
    if not configured:
        pytest.skip("no cua-driver: set SEVN_CUA_PATH or put cua-driver on PATH")
    binary = Path(configured)
    from sevn.computer.caps import computer_use_caps, wayland_session
    from sevn.computer.toolset import x11_windows

    assert wayland_session(dict(os.environ)) is True
    assert computer_use_caps(enabled=True, platform="linux", environ=dict(os.environ)) == [
        "computer_use",
        "computer_use:wayland=partial",
    ]
    xterm = None
    if shutil.which("xterm"):
        xterm = subprocess.Popen(["xterm", "-title", "sevn-wayland-gate"])  # noqa: ASYNC220, S607
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        await asyncio.sleep(2)
        listed = await asyncio.to_thread(
            subprocess.run, [hyprctl, "clients", "-j"], capture_output=True, text=True, check=True
        )
        clients = json.loads(listed.stdout)
        xwayland = {item["pid"] for item in clients if item.get("xwayland")}
        native = {item["pid"] for item in clients if not item.get("xwayland")}
        params = StdioServerParameters(command=str(binary), args=["mcp"], env=dict(os.environ))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("list_windows", {})
        assert not result.is_error, result
        payload = result.structured_content or json.loads(
            "".join(getattr(block, "text", "") for block in result.content)
        )
        kept = x11_windows(dict(payload))["windows"]
        kept_pids = {item["pid"] for item in kept}
        assert kept_pids <= xwayland
        assert not kept_pids & (native - xwayland)
        if xterm is not None:
            assert kept, "the XWayland xterm must stay listed"
    finally:
        if xterm is not None:
            xterm.terminate()
            xterm.wait(timeout=10)
