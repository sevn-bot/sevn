"""The ported CDP engine, per-bot profiles and the browser tools (plan 0060 D1-D4, W2).

Real headless Chromium drives the local fixture pages (convention 11). Tests that
need Chromium take the ``chromium`` fixture, which skips with a reason when none
is installed. Unit tests (profile paths, launch arguments, registration, the
migration) run everywhere.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import secrets
import shutil
import socket
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest
from support.botcore import arm_configured, upgrade_home
from support.browser import REF, browser_bot, browser_tools, ref_for
from support.chat import arm_home, fetch_all
from support.cua import alive
from support.fileserver import FileServer
from support.migrations import down_revision_of, revision_ending, script_head
from support.repo import repo_root

TOOL_NAMES = {
    "browser.open",
    "browser.navigate",
    "browser.snapshot",
    "browser.click",
    "browser.type",
    "browser.press",
    "browser.scroll",
    "browser.screenshot",
    "browser.evaluate",
    "browser.tabs",
    "browser.assist",
    "browser.fill_secret",
}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    arm_home(monkeypatch, home)
    return home


def _connectable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _lan_ip() -> str | None:
    """A non-loopback local IPv4 address (no packet is sent), or ``None``."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    if address.startswith("127.") or ipaddress.ip_address(address).is_unspecified:
        return None
    return address


async def _tcp_listeners(pid: int) -> list[str] | None:
    """``lsof`` LISTEN rows owned by ``pid``; ``None`` when lsof is unavailable."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        process = await asyncio.create_subprocess_exec(
            lsof,
            "-nP",
            "-a",
            "-p",
            str(pid),
            "-iTCP",
            "-sTCP:LISTEN",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        async with asyncio.timeout(10):
            out, _ = await process.communicate()
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
        return None
    return [line for line in out.decode("utf-8", errors="replace").splitlines()[1:] if line.strip()]


async def _until(predicate: object, *, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        result = predicate()  # type: ignore[operator]
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition not met in time")


# --- D2: profiles and launch arguments (unit) --------------------------------


def test_profile_dir_is_per_bot_under_sevn_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.browser.chrome import profile_dir

    home = _home(tmp_path, monkeypatch)
    assert profile_dir("bot_alpha") == home / "browser" / "bot_alpha"
    assert profile_dir("bot_beta") != profile_dir("bot_alpha")


@pytest.mark.parametrize("bad", ["", ".", "..", "../escape", "bot/../../x", "bot\\x", "a b"])
def test_profile_dir_refuses_unsafe_bot_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    from sevn.browser.chrome import profile_dir
    from sevn.browser.errors import BrowserError

    _home(tmp_path, monkeypatch)
    with pytest.raises(BrowserError) as excinfo:
        profile_dir(bad)
    assert excinfo.value.code == "invalid_params"


def test_chrome_args_pipe_mode(tmp_path: Path) -> None:
    from sevn.browser.chrome import chrome_args

    profile = tmp_path / "browser" / "bot_a"
    args = chrome_args(
        profile=profile, transport="pipe", headless=True, environ={}, platform="linux"
    )
    assert "--remote-debugging-pipe" in args
    assert f"--user-data-dir={profile}" in args
    assert "--no-first-run" in args
    assert "--no-default-browser-check" in args
    assert any(arg.startswith("--headless") for arg in args)
    assert not any(arg.startswith("--remote-debugging-port") for arg in args)


def test_chrome_args_port_mode_is_ephemeral_and_loopback(tmp_path: Path) -> None:
    from sevn.browser.chrome import chrome_args

    profile = tmp_path / "browser" / "bot_a"
    args = chrome_args(
        profile=profile, transport="port", headless=False, environ={}, platform="darwin"
    )
    assert "--remote-debugging-port=0" in args
    assert "--remote-debugging-pipe" not in args
    assert not any(arg.startswith("--headless") for arg in args)
    for arg in args:
        if arg.startswith("--remote-debugging-address="):
            assert arg == "--remote-debugging-address=127.0.0.1"
    unspecified = str(ipaddress.IPv4Address(0))
    assert not any(unspecified in arg for arg in args)


@pytest.mark.parametrize(
    ("environ", "headless", "ozone"),
    [
        ({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1"}, False, True),
        ({"WAYLAND_DISPLAY": "wayland-1"}, False, True),
        ({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}, False, False),
        ({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1"}, True, False),
    ],
)
def test_chrome_args_use_native_wayland_when_visible(
    tmp_path: Path, environ: dict[str, str], headless: bool, ozone: bool
) -> None:
    """D13: the visible browser on a Wayland session runs Chromium on Wayland."""
    from sevn.browser.chrome import chrome_args

    args = chrome_args(
        profile=tmp_path / "p",
        transport="pipe",
        headless=headless,
        environ=environ,
        platform="linux",
    )
    assert ("--ozone-platform=wayland" in args) is ozone


@pytest.mark.parametrize(
    ("platform", "environ", "configured", "expected"),
    [
        ("darwin", {}, None, False),
        ("linux", {"DISPLAY": ":99"}, None, False),
        ("linux", {"WAYLAND_DISPLAY": "wayland-1"}, None, False),
        ("linux", {}, None, True),
        ("darwin", {}, True, True),
        ("linux", {}, False, False),
    ],
)
def test_resolve_headless(
    platform: str, environ: dict[str, str], configured: bool | None, expected: bool
) -> None:
    """D2: visible on a Mac or a desktop session; headless without a display."""
    from sevn.browser.chrome import resolve_headless

    assert resolve_headless(configured, platform=platform, environ=environ) is expected


def test_configured_chrome_path_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.browser.chrome import resolve_chrome_executable
    from sevn.config import Settings

    chrome = tmp_path / "my-chrome"
    chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    chrome.chmod(0o755)
    home = tmp_path / "home"
    arm_configured(
        monkeypatch,
        home,
        f'[secrets]\nbackend = "age-file"\n\n[browser]\nchrome_path = {str(chrome)!r}\n',
    )
    assert Path(str(resolve_chrome_executable(Settings.load()))) == chrome


# --- K-REG and K-MIG (unit) --------------------------------------------------


async def test_browser_toolset_registered_deferred_and_gated_by_bot_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.bots import BotService
    from sevn.tools.registry import register_feature_tools, toolsets_for

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    register_feature_tools()
    bot = await BotService().create("Registered browser")
    assert bot.browser_enabled is True
    [browser] = [item for item in toolsets_for(bot) if item.name == "browser"]
    assert browser.eager == set()
    assert browser.deferred >= TOOL_NAMES
    assert {"browser.evaluate", "browser.fill_secret"} <= browser.requires_approval
    off = bot.model_copy(update={"browser_enabled": False})
    assert "browser" not in [item.name for item in toolsets_for(off)]


def test_migrations_single_head() -> None:
    """K-MIG: one head; this plan's revision sits on the prior head (0018_evals)."""
    versions = repo_root() / "host" / "src" / "sevn" / "store" / "migrations" / "versions"
    assert len(list(versions.glob("*_browser_computer.py"))) == 1
    ours = revision_ending("_browser_computer")
    assert script_head()
    assert down_revision_of(ours) == "0018_evals"


def _insert_bot_at_0016(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.execute("""
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'ask', 'bots/fixture', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """)


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    """K-MIG: a database at 0016 with a bot keeps it; the bot gets browser_enabled = 1."""
    from alembic import command
    from sevn.store.db import _alembic_config

    path = tmp_path / "previous.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "0016_routines")
    _insert_bot_at_0016(path)
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        row = db.execute(
            "SELECT id, name, approval_policy, browser_enabled FROM bots WHERE id='bot_fixture'"
        ).fetchone()
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        columns = {item[1] for item in db.execute("PRAGMA table_info(browser_profiles)")}
    assert row == ("bot_fixture", "Fixture", "ask", 1)
    assert "browser_profiles" in tables
    assert "bot_id" in columns
    command.downgrade(config, "0016_routines")
    with sqlite3.connect(path) as db:
        kept = db.execute("SELECT id FROM bots").fetchall()
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
    assert kept == [("bot_fixture",)]
    assert "browser_profiles" not in tables


# --- engine with real Chromium -----------------------------------------------


async def test_launch_dedicated_profile_persists_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chromium: Path, pages: FileServer
) -> None:
    from sevn.browser.lifecycle import launch

    home = _home(tmp_path, monkeypatch)
    value = secrets.token_hex(8)
    url = pages.url("login.html")
    browser = await launch("bot_cookie", chrome_path=chromium, headless=True)
    try:
        assert browser.profile == home / "browser" / "bot_cookie"
        page = await browser.page()
        await page.goto(url)
        await page.evaluate(f"document.cookie = 'sevn_probe={value}; max-age=3600; path=/'")
    finally:
        await browser.close()
    again = await launch("bot_cookie", chrome_path=chromium, headless=True)
    try:
        page = await again.page()
        await page.goto(url)
        assert f"sevn_probe={value}" in await page.evaluate("document.cookie")
    finally:
        await again.close()
    other = await launch("bot_other", chrome_path=chromium, headless=True)
    try:
        page = await other.page()
        await page.goto(url)
        assert "sevn_probe" not in await page.evaluate("document.cookie")
    finally:
        await other.close()


async def test_flattened_sessions_route_iframe_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chromium: Path, pages: FileServer
) -> None:
    """A cross-site iframe gets its own flattened session; its events reach only it."""
    from sevn.browser.lifecycle import launch

    _home(tmp_path, monkeypatch)
    browser = await launch(
        "bot_frames", chrome_path=chromium, headless=True, extra_args=("--site-per-process",)
    )
    try:
        page = await browser.page()
        await page.goto(pages.url("iframe.html"))
        frame_ids: list[str] = []

        async def frame_target() -> bool:
            for info in await browser.session.get_targets():
                if info.get("type") == "iframe" and "frame.html" in str(info.get("url", "")):
                    frame_ids.append(str(info["targetId"]))
                    return True
            return False

        await _until(frame_target)
        child = await browser.session.session_for(frame_ids[0])
        assert child.session_id
        assert child.session_id != page.session.session_id
        seen_child: list[dict[str, object]] = []
        seen_page: list[dict[str, object]] = []
        child.on("Runtime.consoleAPICalled", seen_child.append)
        page.session.on("Runtime.consoleAPICalled", seen_page.append)
        await child.send("Runtime.enable")
        await page.session.send("Runtime.enable")
        await child.send("Runtime.evaluate", {"expression": "console.log('from-child-frame')"})
        await _until(lambda: any("from-child-frame" in json.dumps(m) for m in seen_child))
        assert all(message.get("sessionId") == child.session_id for message in seen_child)
        await asyncio.sleep(0.2)
        assert not any("from-child-frame" in json.dumps(m) for m in seen_page)
        href = await child.send(
            "Runtime.evaluate", {"expression": "location.href", "returnByValue": True}
        )
        assert str(href["result"]["value"]).endswith("/frame.html")
    finally:
        await browser.close()


async def test_navigate_waits_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    opened = await tools["browser.open"](url=pages.url("login.html"))
    assert opened["url"].endswith("/login.html")
    assert opened["target_id"]
    started = time.monotonic()
    result = await tools["browser.navigate"](url=pages.url("nav.html"))
    assert time.monotonic() - started >= 0.9, "navigate returned before the load event"
    assert result["title"] == "Navigation fixture (loaded)"
    assert result["url"].endswith("/nav.html")


async def test_snapshot_refs_and_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    small = await tools["browser.snapshot"]()
    assert small["truncated"] is False
    assert small["title"] == "Login fixture"
    refs = {
        ref_for(small["snapshot"], "textbox", "Username"),
        ref_for(small["snapshot"], "textbox", "Password"),
        ref_for(small["snapshot"], "button", "Sign in"),
    }
    assert len(refs) == 3
    await tools["browser.navigate"](url=pages.url("list.html"))
    large = await tools["browser.snapshot"]()
    assert len(large["snapshot"]) <= 12_000
    assert large["truncated"] is True
    found = REF.findall(large["snapshot"])
    assert len(found) == len(set(found)) > 10
    assert "Item 001" in large["snapshot"]


async def test_click_type_press_by_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    snap = (await tools["browser.snapshot"]())["snapshot"]
    typed = await tools["browser.type"](ref=ref_for(snap, "textbox", "Username"), text="clicker")
    assert typed.get("ok") is True, typed
    await tools["browser.type"](ref=ref_for(snap, "textbox", "Password"), text="pw-12345")
    clicked = await tools["browser.click"](ref=ref_for(snap, "button", "Sign in"))
    assert clicked.get("ok") is True, clicked
    after = (await tools["browser.snapshot"]())["snapshot"]
    assert "Signed in as clicker (password length 8)" in after

    await tools["browser.navigate"](url=pages.url("login.html"))
    snap = (await tools["browser.snapshot"]())["snapshot"]
    await tools["browser.type"](ref=ref_for(snap, "textbox", "Username"), text="presser")
    await tools["browser.type"](ref=ref_for(snap, "textbox", "Password"), text="abc")
    pressed = await tools["browser.press"](key="Enter")
    assert pressed.get("ok") is True, pressed
    after = (await tools["browser.snapshot"]())["snapshot"]
    assert "Signed in as presser (password length 3)" in after
    scrolled = await tools["browser.scroll"](direction="down")
    assert scrolled.get("ok") is True, scrolled


async def test_stale_ref_after_navigation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("nav-2.html"))
    snap = (await tools["browser.snapshot"]())["snapshot"]
    button = ref_for(snap, "button", "Second page button")
    await tools["browser.navigate"](url=pages.url("nav.html"))
    stale = await tools["browser.click"](ref=button)
    assert stale["error"] == "stale_ref"
    assert "snapshot" in stale["message"]
    stale_type = await tools["browser.type"](ref=button, text="x")
    assert stale_type["error"] == "stale_ref"
    fresh = (await tools["browser.snapshot"]())["snapshot"]
    link = ref_for(fresh, "link", "Page two")
    assert (await tools["browser.click"](ref=link)).get("ok") is True

    async def on_page_two() -> bool:
        listed = await tools["browser.tabs"](action="list")
        return any(tab["active"] and tab["url"].endswith("/nav-2.html") for tab in listed["tabs"])

    await _until(on_page_two)
    after_click = await tools["browser.click"](ref=link)
    assert after_click["error"] == "stale_ref"


async def test_popup_tab_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("popup.html"))
    before = await tools["browser.tabs"](action="list")
    assert len(before["tabs"]) == 1
    snap = (await tools["browser.snapshot"]())["snapshot"]
    await tools["browser.click"](ref=ref_for(snap, "button", "Open popup"))

    async def popup_listed() -> bool:
        listed = await tools["browser.tabs"](action="list")
        return any(tab["url"].endswith("/nav-2.html") for tab in listed["tabs"])

    await _until(popup_listed)
    listed = (await tools["browser.tabs"](action="list"))["tabs"]
    assert len(listed) == 2
    assert {"target_id", "url", "title", "active"} <= set(listed[0])
    assert sum(1 for tab in listed if tab["active"]) == 1


@pytest.mark.parametrize("policy", ["ask", "auto"])
async def test_evaluate_requires_approval_under_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    policy: str,
) -> None:
    """D4: evaluate never runs unapproved, even under auto; approval then runs it."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy=policy)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    script = "document.title = 'evaluated'; 41 + 1"
    asked = await tools["browser.evaluate"](expression=script)
    assert asked["error"] == "approval_required"
    assert str(asked["pending_id"]).startswith("pend_")
    [row] = fetch_all(
        tmp_path,
        "SELECT kind, status, payload FROM pending_requests WHERE id=?",
        (asked["pending_id"],),
    )
    assert (row["kind"], row["status"]) == ("approval", "waiting")
    assert json.loads(row["payload"])["name"] == "browser.evaluate"
    listed = await tools["browser.tabs"](action="list")
    assert [tab["title"] for tab in listed["tabs"]] == ["Login fixture"]

    approved = browser_tools(bot.id, agent.id, approved=True)
    ran = await approved["browser.evaluate"](expression=script)
    assert ran["value"] == 42
    listed = await approved["browser.tabs"](action="list")
    assert [tab["title"] for tab in listed["tabs"]] == ["evaluated"]


async def test_evaluate_is_deferred_for_approval_in_a_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """D4 in a live Pydantic AI turn: evaluate asks before running, even under ask/auto."""
    from support.computer import run_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="ask")
    record = await run_turn(
        bot,
        agent,
        [
            ("search_tools", {"queries": ["browser"]}),
            ("browser.open", {"url": pages.url("login.html")}),
            ("browser.evaluate", {"expression": "document.title = 'ran'; 41 + 1"}),
        ],
    )
    assert "browser.evaluate" in record.approvals()
    tools = browser_tools(bot.id, agent.id)
    assert [tab["title"] for tab in (await tools["browser.tabs"](action="list"))["tabs"]] == [
        "Login fixture"
    ]


def test_browser_toolset_fails_closed_when_profile_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.browser.tools import browser_allowed
    from sevn.domain.bots import BotRecord
    from sevn.domain.errors import DomainError

    def broken() -> object:
        raise DomainError("invalid_params", "cannot read control.toml")

    monkeypatch.setattr("sevn.control.profile.effective", broken)
    bot = BotRecord.model_validate(
        {
            "id": "bot_fail_closed",
            "name": "Fail closed",
            "title": "",
            "scope": "",
            "instructions": "",
            "avatar": "",
            "runtime": "pydantic_ai",
            "model": "",
            "effort": None,
            "access": "workspace",
            "approval_policy": "ask",
            "network": "off",
            "folder_id": None,
            "workspace_path": "bots/fail",
            "paused": False,
            "can_create_bots": False,
            "created_by": "owner",
            "created_by_agent_id": None,
            "created_from_message_id": None,
            "backup_runtime": None,
            "backup_model": None,
            "notifications": False,
            "reply_aloud": False,
            "browser_enabled": True,
            "computer_use": False,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    assert browser_allowed(bot) is False


async def test_evaluate_runs_under_allow_all_capped_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    from sevn.browser.tools import EVALUATE_LIMIT
    from sevn.secrets.registry import register

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    assert (await tools["browser.evaluate"](expression="6 * 7"))["value"] == 42
    big = await tools["browser.evaluate"](expression="'x'.repeat(200000)")
    assert big["truncated"] is True
    assert EVALUATE_LIMIT <= 16_000
    assert len(json.dumps(big["value"])) <= EVALUATE_LIMIT + 64
    value = secrets.token_urlsafe(24)
    register("canary/evaluate", value)
    leaked = await tools["browser.evaluate"](expression=f"'token=' + {value!r}")
    assert value not in json.dumps(leaked)
    assert "«redacted:canary/evaluate»" in json.dumps(leaked, ensure_ascii=False)


async def test_screenshot_png(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    from pydantic_ai.messages import BinaryContent

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    shot = await tools["browser.screenshot"]()
    assert isinstance(shot, BinaryContent)
    assert shot.media_type == "image/png"
    assert shot.data[:8] == PNG_MAGIC
    width = int.from_bytes(shot.data[16:20], "big")
    height = int.from_bytes(shot.data[20:24], "big")
    assert width > 0
    assert height > 0


_FAKE_CHROME = """\
#!{python}
import subprocess, sys, time
from pathlib import Path

HOLD = '''
import socket, sys, time
from pathlib import Path
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen()
Path(sys.argv[1]).write_text(f"{{__import__('os').getpid()}} {{server.getsockname()[1]}}")
time.sleep(120)
'''
marker = Path({marker!r})
subprocess.Popen([sys.executable, "-c", HOLD, str(marker)])
for _ in range(100):
    if marker.exists() and marker.read_text().strip():
        break
    time.sleep(0.05)
sys.stderr.write("fake chrome crashed during start\\n")
sys.exit(3)
"""


@pytest.mark.parametrize("transport", ["pipe", "port"])
async def test_chrome_start_failure_leaves_no_process_or_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A Chrome that dies during start: a typed error, no orphan child, no open port."""
    from sevn.browser.errors import BrowserError
    from sevn.browser.lifecycle import launch

    _home(tmp_path, monkeypatch)
    marker = tmp_path / "child.txt"
    fake = tmp_path / "fake-chrome"
    fake.write_text(_FAKE_CHROME.format(python=sys.executable, marker=str(marker)), "utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(BrowserError) as excinfo:
        await launch(
            "bot_crash", chrome_path=fake, headless=True, transport=transport, start_timeout=10.0
        )
    assert excinfo.value.code == "chrome_start_failed"
    assert excinfo.value.message
    pid_text, port_text = marker.read_text(encoding="utf-8").split()
    pid, port = int(pid_text), int(port_text)
    try:
        await _until(lambda: not alive(pid), timeout_s=5.0)
        assert not _connectable("127.0.0.1", port)
    finally:
        if alive(pid):
            os.kill(pid, 9)


async def test_missing_chrome_binary_is_chrome_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.browser.errors import BrowserError
    from sevn.browser.lifecycle import launch

    home = _home(tmp_path, monkeypatch)
    with pytest.raises(BrowserError) as excinfo:
        await launch("bot_missing", chrome_path=tmp_path / "no-such-chrome", headless=True)
    assert excinfo.value.code == "chrome_not_found"
    profile = home / "browser" / "bot_missing"
    assert not (profile / "SingletonLock").exists()


async def test_shutdown_kills_chrome_and_releases_profile_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chromium: Path
) -> None:
    from sevn.browser.lifecycle import launch

    _home(tmp_path, monkeypatch)
    browser = await launch("bot_shutdown", chrome_path=chromium, headless=True, transport="port")
    pid, port, profile = browser.pid, browser.debug_port, browser.profile
    assert isinstance(port, int)
    lock = profile / "SingletonLock"
    if "headless" not in chromium.name:
        assert lock.is_symlink() or lock.exists(), "Chrome holds the profile lock while running"
    await browser.close()
    assert not alive(pid)
    assert not lock.is_symlink()
    assert not lock.exists()
    assert not _connectable("127.0.0.1", port)
    again = await launch("bot_shutdown", chrome_path=chromium, headless=True)
    try:
        assert again.pid != pid
        page = await again.page()
        assert await page.evaluate("1 + 1") == 2
    finally:
        await again.close()


async def test_debug_endpoint_not_on_non_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chromium: Path
) -> None:
    from sevn.browser.lifecycle import fetch_browser_ws_url, launch

    _home(tmp_path, monkeypatch)
    port_mode = await launch("bot_port", chrome_path=chromium, headless=True, transport="port")
    try:
        assert port_mode.transport == "port"
        port = port_mode.debug_port
        assert isinstance(port, int)
        assert port > 0
        assert _connectable("127.0.0.1", port)
        assert fetch_browser_ws_url(f"http://127.0.0.1:{port}").startswith("ws://127.0.0.1:")
        lan = _lan_ip()
        if lan is not None:
            assert not _connectable(lan, port), "the DevTools port must bind loopback only"
    finally:
        await port_mode.close()

    pipe_mode = await launch("bot_pipe", chrome_path=chromium, headless=True, transport="pipe")
    try:
        assert pipe_mode.transport == "pipe"
        assert pipe_mode.debug_port is None
        assert not (pipe_mode.profile / "DevToolsActivePort").exists()
        page = await pipe_mode.page()
        assert await page.evaluate("1 + 1") == 2
        listeners = await _tcp_listeners(pipe_mode.pid)
        if listeners is not None:
            assert listeners == [], listeners
    finally:
        await pipe_mode.close()


def test_doctor_reports_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W5: ``sevn doctor`` names the Chrome it would launch, so a container shows chromium."""
    from sevn.cli import app
    from typer.testing import CliRunner

    chrome = tmp_path / "chromium"
    chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    chrome.chmod(0o755)
    arm_configured(
        monkeypatch,
        tmp_path / "home",
        f'[secrets]\nbackend = "age-file"\n\n[browser]\nchrome_path = {str(chrome)!r}\n',
    )
    result = CliRunner().invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["browser"]
    assert report["chrome"] == str(chrome)
    assert isinstance(report["headless"], bool)


async def test_delete_purge_closes_browser_and_removes_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    from sevn.browser.chrome import profile_dir
    from sevn.browser.lifecycle import running
    from sevn.domain.bots import BotService

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    profile = profile_dir(bot.id)
    log = profile.parent / f"{bot.id}.chrome.log"
    assert profile.is_dir()
    assert log.is_file()
    assert running(bot.id) is not None
    await BotService().delete(bot.id, purge=True)
    assert running(bot.id) is None
    assert not profile.exists()
    assert not log.exists()


async def test_launch_cancellation_stops_chrome_and_clears_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chromium: Path
) -> None:
    import sevn.browser.lifecycle as lifecycle
    from support.cua import alive

    _home(tmp_path, monkeypatch)
    stopped: list[int] = []
    real_stop = lifecycle.stop_group

    async def record(process: asyncio.subprocess.Process, *, grace: float) -> None:
        stopped.append(process.pid)
        await real_stop(process, grace=grace)

    async def cancelled(*_args: object, **_kwargs: object) -> object:
        raise asyncio.CancelledError

    monkeypatch.setattr(lifecycle, "stop_group", record)
    monkeypatch.setattr(lifecycle, "_connect", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await lifecycle.launch("bot_cancel", chrome_path=chromium, headless=True)
    assert stopped, "the spawned Chrome was not stopped on cancellation"
    assert not alive(stopped[0])
    assert lifecycle.running("bot_cancel") is None
    assert not (lifecycle.profile_dir("bot_cancel") / "SingletonLock").exists()


async def test_bots_update_can_turn_browser_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.browser.tools import browser_allowed
    from sevn.domain.bots import BotService

    _home(tmp_path, monkeypatch)
    await upgrade_home(tmp_path / "home")
    bot = await BotService().create("Browser off")
    assert browser_allowed(bot) is True
    updated, applied = await BotService().update(
        bot.id, browser_enabled=False, fields={"browser_enabled"}
    )
    assert updated.browser_enabled is False
    assert applied == {"browser_enabled": False}
    assert browser_allowed(updated) is False


async def test_browser_switch_off_stops_built_tools_without_launching_chrome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A running turn's already-built tools re-read the switch on every call."""
    from sevn.browser.lifecycle import running
    from sevn.domain.bots import BotService

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await BotService().update(bot.id, browser_enabled=False, fields={"browser_enabled"})
    result = await tools["browser.open"](url=pages.url("login.html"))
    assert isinstance(result, dict) and result["error"] == "disabled"
    assert running(bot.id) is None

    await BotService().update(bot.id, browser_enabled=True, fields={"browser_enabled"})
    reopened = browser_tools(bot.id, agent.id)
    assert (await reopened["browser.open"](url=pages.url("login.html")))["title"] == "Login fixture"
    await BotService().update(bot.id, browser_enabled=False, fields={"browser_enabled"})
    refused = await reopened["browser.navigate"](url=pages.url("nav.html"))
    assert isinstance(refused, dict) and refused["error"] == "disabled"
    listed = await reopened["browser.tabs"](action="list")
    assert isinstance(listed, dict) and listed["error"] == "disabled"
    assert running(bot.id) is not None


def test_mcp_bridge_maps_browser_screenshot_to_image_content() -> None:
    import base64

    from mcp import types
    from pydantic_ai.messages import BinaryContent
    from sevn.mcp_bridge.server import _result

    result = _result(BinaryContent(data=b"\x89PNG", media_type="image/png"))
    [block] = result.content
    assert isinstance(block, types.ImageContent)
    assert block.mime_type == "image/png"
    assert base64.b64decode(block.data) == b"\x89PNG"
