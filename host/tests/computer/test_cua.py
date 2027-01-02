"""Computer use through Cua Driver (plan 0060 D8-D11, W4).

A fake ``cua-driver`` (``fakes/fake_cua_driver.py``) stands in for the real one:
it answers ``serve``/``call``/``doctor``/``mcp-config`` and runs a fake MCP server
for ``mcp``. Release archives come from a loopback file server. The live gates
(``@pytest.mark.live``) give a bot a real driver from ``SEVN_CUA_PATH`` or ``PATH`` and
skip only on a machine that cannot run them.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured
from support.chat import arm_home, connected, fetch_all
from support.computer import (
    SEARCH,
    TEXTEDIT,
    computer_bot,
    computer_toml,
    eventually,
    live_computer,
    png_size,
    run_turn,
)
from support.cua import (
    PINNED_ASSETS,
    PINNED_SHA256,
    PINNED_TAG,
    VERSION,
    FakeDriver,
    alive,
    driver_tarball,
    fake_binary,
    fake_driver,
    sha256,
    tarball_with,
)
from support.fileserver import serve_files
from support.repo import repo_root


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver")
    yield fake
    fake.cleanup()


async def _until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


def _pins(base_url: str, assets: dict[str, tuple[str, str]]) -> Any:
    from sevn.computer.cua_install import CuaPins

    return CuaPins.model_validate(
        {
            "version": VERSION,
            "tag": PINNED_TAG,
            "base_url": base_url,
            "assets": {
                key: {"name": name, "sha256": digest} for key, (name, digest) in assets.items()
            },
        }
    )


# --- settings ----------------------------------------------------------------


def test_settings_defaults_keep_computer_use_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings

    arm_configured(monkeypatch, tmp_path)
    settings = Settings.load()
    assert settings.computer_use.enabled is False
    assert settings.computer.idle_stop == timedelta(minutes=10)
    assert settings.computer.cua_path is None


# --- D8: install -------------------------------------------------------------


def test_bundled_pins_match_w0_record() -> None:
    from sevn.computer.cua_install import load_pins

    pins = load_pins()
    assert pins.version == VERSION
    assert pins.tag == PINNED_TAG
    assert pins.base_url == f"https://github.com/trycua/cua/releases/download/{PINNED_TAG}"
    assert set(pins.assets) == set(PINNED_SHA256)
    for key, digest in PINNED_SHA256.items():
        assert pins.assets[key].sha256 == digest, key
        assert pins.assets[key].name == PINNED_ASSETS[key], key


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Darwin", "arm64", "darwin-arm64"),
        ("Darwin", "x86_64", "darwin-x64"),
        ("Linux", "x86_64", "linux-x64"),
        ("Linux", "amd64", "linux-x64"),
        ("Linux", "aarch64", "linux-arm64"),
        ("Linux", "arm64", "linux-arm64"),
    ],
)
def test_platform_key(system: str, machine: str, expected: str) -> None:
    from sevn.computer.cua_install import platform_key

    assert platform_key(system=system, machine=machine) == expected


@pytest.mark.parametrize(("system", "machine"), [("Windows", "AMD64"), ("Linux", "riscv64")])
def test_platform_key_unsupported(system: str, machine: str) -> None:
    from sevn.computer.cua_install import platform_key
    from sevn.computer.errors import ComputerError

    with pytest.raises(ComputerError) as excinfo:
        platform_key(system=system, machine=machine)
    assert excinfo.value.code == "unsupported_platform"


@pytest.mark.parametrize("key", ["linux-x64", "darwin-arm64"])
async def test_install_checks_sha256_and_refuses_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from sevn.computer.cua_install import install
    from sevn.computer.errors import ComputerError

    home = tmp_path / "home"
    arm_home(monkeypatch, home)
    archive = driver_tarball(key, binary=fake_binary("installed"))
    name = PINNED_ASSETS[key]
    managed = home / "runtimes" / "cua-driver"
    with serve_files(tmp_path / "release") as server:
        server.put(name, archive)
        wrong = _pins(server.base, {key: (name, sha256(b"something else"))})
        with pytest.raises(ComputerError) as excinfo:
            await install(pins=wrong, platform=key)
        assert excinfo.value.code == "checksum_mismatch"
        assert not (managed / VERSION).exists()
        leftovers = list(managed.rglob("cua-driver")) if managed.exists() else []
        assert leftovers == []

        right = _pins(server.base, {key: (name, sha256(archive))})
        path = await install(pins=right, platform=key)
    # The release server is gone: a second install must find the copy, also in the app bundle.
    assert await install(pins=right, platform=key) == path
    assert path.is_file()
    assert path.name == "cua-driver"
    assert (managed / VERSION) in path.parents
    assert os.access(path, os.X_OK)
    ran = await asyncio.to_thread(
        subprocess.run, [str(path)], capture_output=True, text=True, check=True, timeout=10
    )
    assert "installed" in ran.stdout


async def test_install_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.computer.cua_install import install

    arm_home(monkeypatch, tmp_path / "home")
    archive = driver_tarball("linux-x64", binary=fake_binary("once"))
    name = PINNED_ASSETS["linux-x64"]
    with serve_files(tmp_path / "release") as server:
        server.put(name, archive)
        pins = _pins(server.base, {"linux-x64": (name, sha256(archive))})
        first = await install(pins=pins, platform="linux-x64")
        second = await install(pins=pins, platform="linux-x64")
        downloads = [path for path in server.requests if path.endswith(name)]
    assert first == second
    assert len(downloads) == 1


@pytest.mark.parametrize(
    "members",
    [
        [("file", "../../../../outside/pwned", "x")],
        [("file", "{outside}/pwned", "x")],
        [("symlink", "link", "{outside}/pwned")],
        [("symlink", "link", "../../../../outside/pwned")],
        [("hardlink", "link", "{outside}/mine")],
        [("hardlink", "link", "../../../../outside/mine")],
        [("symlink", "dir", "../../../../outside"), ("file", "dir/pwned", "x")],
    ],
    ids=[
        "dotdot",
        "absolute",
        "symlink-absolute",
        "symlink-dotdot",
        "hardlink-absolute",
        "hardlink-dotdot",
        "through-symlinked-dir",
    ],
)
async def test_install_refuses_archive_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, members: list[tuple[str, str, str]]
) -> None:
    from sevn.computer.cua_install import install
    from sevn.computer.errors import ComputerError

    home = tmp_path / "home"
    arm_home(monkeypatch, home)
    # Four levels up from ``home/runtimes/.tmp/<staging>/`` is ``tmp_path``.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mine").write_text("the user's own file", encoding="utf-8")
    filled = [
        (kind, name.format(outside=outside), to.format(outside=outside))
        for kind, name, to in members
    ]
    archive = tarball_with(*filled)
    name = PINNED_ASSETS["linux-x64"]
    with serve_files(tmp_path / "release") as server:
        server.put(name, archive)
        pins = _pins(server.base, {"linux-x64": (name, sha256(archive))})
        with pytest.raises(ComputerError) as excinfo:
            await install(pins=pins, platform="linux-x64")
    assert excinfo.value.code == "invalid_archive"
    assert [path.name for path in outside.iterdir()] == ["mine"]
    assert (outside / "mine").stat().st_nlink == 1
    left = [path.name for path in (home / "runtimes").rglob("*")]
    assert left == [".tmp"], "no download, staging directory or install"


def test_install_never_pipes_to_a_shell() -> None:
    """D8: never ``curl … | sh`` from code."""
    package = repo_root() / "host" / "src" / "sevn" / "computer"
    assert (package / "cua_install.py").is_file(), "the installer module must exist"
    source = sorted(package.rglob("*.py"))
    for path in source:
        text = path.read_text(encoding="utf-8")
        for needle in ("| sh", "|sh", "| bash", "|bash", "install.sh"):
            assert needle not in text, (path.name, needle)


async def test_resolve_prefers_configured_path_then_managed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    from sevn.computer.cua_install import install, resolve_driver
    from sevn.config import Settings

    home = tmp_path / "home"
    arm_configured(monkeypatch, home, computer_toml(None))
    assert resolve_driver(Settings.load()) is None
    archive = driver_tarball("linux-x64", binary=fake_binary("managed"))
    name = PINNED_ASSETS["linux-x64"]
    with serve_files(tmp_path / "release") as server:
        server.put(name, archive)
        managed = await install(
            pins=_pins(server.base, {"linux-x64": (name, sha256(archive))}), platform="linux-x64"
        )
    found = resolve_driver(Settings.load())
    assert found is not None
    assert (found.path, found.source) == (managed, "managed")
    (home / "config.toml").write_text(computer_toml(driver), encoding="utf-8")
    found = resolve_driver(Settings.load())
    assert found is not None
    assert (found.path, found.source) == (driver.path, "user")


# --- D9: daemon --------------------------------------------------------------


async def test_daemon_start_health_restart_idle_stop(driver: FakeDriver) -> None:
    from sevn.computer.cua_daemon import CuaDaemon

    daemon = CuaDaemon(driver.path, idle_stop=0.6, backoff=0.05)
    try:
        assert daemon.running is False
        assert driver.serve_count() == 0, "the daemon starts on first use only"
        await daemon.ensure_started()
        first = driver.serve_pid()
        assert first is not None
        assert daemon.pid == first
        assert await daemon.health() is True
        assert any(argv[:1] in (["call"], ["status"]) for argv in driver.calls())

        driver.kill_serve()
        await _until(lambda: not alive(first))
        assert await daemon.health() is False
        await daemon.ensure_started()
        second = driver.serve_pid()
        assert second is not None
        assert second != first
        assert driver.serve_count() == 2

        await _until(lambda: driver.serve_pid() is None, timeout_s=3.0)
        assert daemon.running is False
        await daemon.ensure_started()
        assert driver.serve_pid() is not None
    finally:
        await daemon.stop()
    await _until(lambda: driver.serve_pid() is None)


async def test_daemon_use_defers_idle_stop(driver: FakeDriver) -> None:
    from sevn.computer.cua_daemon import CuaDaemon

    daemon = CuaDaemon(driver.path, idle_stop=0.5, backoff=0.05)
    try:
        await daemon.ensure_started()
        for _ in range(6):
            daemon.touch()
            await asyncio.sleep(0.2)
        assert driver.serve_pid() is not None
        assert driver.serve_count() == 1
    finally:
        await daemon.stop()


async def test_daemon_gives_up_after_three_tries(driver: FakeDriver) -> None:
    from sevn.computer.cua_daemon import CuaDaemon
    from sevn.computer.errors import ComputerError

    driver.configure(serve="exit")
    daemon = CuaDaemon(driver.path, idle_stop=5.0, backoff=0.05)
    try:
        with pytest.raises(ComputerError) as excinfo:
            await daemon.ensure_started()
        assert excinfo.value.code == "driver_unavailable"
        assert driver.serve_count() == 3
    finally:
        await daemon.stop()


# --- D10: toolset wiring -----------------------------------------------------


@pytest.mark.parametrize(
    ("bot_on", "host_on"), [(True, True), (True, False), (False, True), (False, False)]
)
async def test_toolset_attached_only_when_both_switches_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, bot_on: bool, host_on: bool
) -> None:
    from sevn.computer.toolset import GUIDANCE, computer_enabled
    from sevn.config import Settings

    bot, agent = await computer_bot(tmp_path, monkeypatch, driver, bot_on=bot_on, host_on=host_on)
    both = bot_on and host_on
    assert computer_enabled(bot, Settings.load()) is both
    record = await run_turn(bot, agent, [SEARCH])
    assert ("list_windows" in record.offered()) is both
    assert ("get_window_state" in record.offered()) is both
    first_line = GUIDANCE.strip().splitlines()[0]
    assert (first_line in record.instructions()) is both
    if not both:
        assert driver.calls() == [], "a switched-off host must not start cua-driver"


def test_guidance_carries_the_skill_notes() -> None:
    from sevn.computer.toolset import GUIDANCE

    text = GUIDANCE.lower()
    assert "get_window_state" in GUIDANCE
    assert "snapshot" in text
    assert "foreground" in text
    assert "ask" in text


@pytest.mark.parametrize(("bot_on", "host_on"), [(True, True), (True, False), (False, True)])
async def test_cli_runtimes_get_cua_mcp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, bot_on: bool, host_on: bool
) -> None:
    from sevn.computer.toolset import cli_mcp_servers
    from sevn.config import Settings

    bot, _agent = await computer_bot(tmp_path, monkeypatch, driver, bot_on=bot_on, host_on=host_on)
    servers = await cli_mcp_servers(bot, Settings.load())
    if bot_on and host_on:
        assert servers == {"cua-driver": {"command": str(driver.path), "args": ["mcp"]}}
        assert ["mcp-config"] in [argv[:1] for argv in driver.calls()]
    else:
        assert servers == {}
        assert driver.calls() == []


@pytest.mark.parametrize("bot_on", [True, False])
async def test_claude_session_mcp_servers_include_cua(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, bot_on: bool
) -> None:
    """The CLI runtime session gets the driver behind sevn's filter, next to the sevn bridge."""
    from fakes.fake_claude import FakeClaudeClient
    from sevn.runtime.runtimes.claude import ClaudeRuntime

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(computer_toml(driver), encoding="utf-8")
    async with connected(home, monkeypatch):
        _bot, agent = await computer_bot(
            home, monkeypatch, driver, bot_on=bot_on, runtime="claude", access="full"
        )
        fake = FakeClaudeClient()
        runtime = ClaudeRuntime(client=fake)
        await runtime.open(agent)
        try:
            servers = fake.connects[-1]["mcp_servers"]
            assert "sevn" in servers
            if bot_on:
                entry = dict(servers["cua-driver"])
                assert entry["command"] == sys.executable
                isolated, script, *command = entry["args"]
                assert (isolated, Path(script).name) == ("-I", "mcp_filter.py")
                assert command == [str(driver.path), "mcp"]
            else:
                assert "cua-driver" not in servers
        finally:
            await runtime.close(agent.id)


# --- D11: action log and risk ------------------------------------------------


def _state_then(call: tuple[str, dict[str, Any]]) -> list[Any]:
    return [SEARCH, ("get_window_state", dict(TEXTEDIT)), call]


async def test_actions_logged_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    from sevn.runtime.worker import bind
    from sevn.secrets.registry import register

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(computer_toml(driver), encoding="utf-8")
    value = secrets.token_urlsafe(24)
    async with connected(home, monkeypatch) as (host, _client):
        bind(host.hub)
        bot, agent = await computer_bot(home, monkeypatch, driver, policy="allow_all")
        register("canary/cua", value)
        record = await run_turn(
            bot,
            agent,
            [
                SEARCH,
                ("list_windows", {}),
                ("get_window_state", dict(TEXTEDIT)),
                (
                    "type_text",
                    {**TEXTEDIT, "element_token": "s0000beef:2", "text": f"user {value}"},
                ),
                ("click", {**TEXTEDIT, "element_token": "s0000beef:4"}),
            ],
        )
        assert "turn_finished" in [event.kind for event in record.events]
        assert driver.tool_calls("type_text"), "allow_all runs the action"
        rows = fetch_all(
            home,
            "SELECT bot_id, agent_id, tool, target_app, target_window, args_redacted, "
            "result_status, at FROM computer_actions WHERE bot_id=? ORDER BY at, rowid",
            (bot.id,),
        )
        tools = [row["tool"] for row in rows]
        assert tools == ["list_windows", "get_window_state", "type_text", "click"]
        for row in rows:
            assert row["agent_id"] == agent.id
            assert row["result_status"] == "ok"
            assert row["at"]
            assert value not in str(row["args_redacted"])
        typed = rows[2]
        assert typed["target_app"] == "TextEdit"
        assert "12" in str(typed["target_window"])
        assert "«redacted:canary/cua»" in str(typed["args_redacted"])
        events = fetch_all(
            home, "SELECT payload FROM events WHERE type='computer.action' ORDER BY seq"
        )
        assert [json.loads(row["payload"])["tool"] for row in events] == tools
        assert all(value not in row["payload"] for row in events)


@pytest.mark.parametrize(
    "field",
    [
        {"role": "AXTextField", "subrole": "AXSecureTextField"},
        {"role": "AXSecureTextField"},
        {"role": "password text"},
    ],
    ids=["macos-subrole", "macos-role", "at-spi"],
)
@pytest.mark.parametrize(("policy", "asks"), [("ask", True), ("auto", True), ("allow_all", False)])
async def test_password_field_typing_needs_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: FakeDriver,
    field: dict[str, str],
    policy: str,
    asks: bool,
) -> None:
    """The label gives nothing away, so only the role or subrole can mark the field."""
    driver.configure(elements=[{"element_index": 3, "label": "Field", **field}])
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver, policy=policy)
    typed = {**TEXTEDIT, "element_token": "s0000beef:3", "text": "hunter-fixture"}
    record = await run_turn(bot, agent, _state_then(("type_text", typed)))
    if asks:
        assert "type_text" in record.approvals()
        assert driver.tool_calls("type_text") == []
    else:
        assert "type_text" not in record.approvals()
        assert len(driver.tool_calls("type_text")) == 1


@pytest.mark.parametrize("view", ["0.73", "0.34"])
async def test_snapshot_rows_are_requested_for_the_risk_check_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, view: str
) -> None:
    """Current drivers send ``elements`` only when asked; 0.34 always sends them."""
    driver.configure(view=view)
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver, policy="ask")
    typed = {**TEXTEDIT, "element_token": "s0000beef:2", "text": "fixture-user"}
    record = await run_turn(bot, agent, _state_then(("type_text", typed)))
    assert record.approvals() == [], "sevn knows the field from the snapshot"
    [call] = driver.tool_calls("get_window_state")
    [seen] = record.returned("get_window_state")
    assert "[2] AXTextField" in seen["tree_markdown"]
    if view == "0.73":
        assert call["args"]["tree_format"] == "both"
        assert "elements" not in seen, "the model did not ask for the second copy"
    else:
        assert "tree_format" not in call["args"]


async def test_plain_field_typing_runs_without_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver, policy="ask")
    typed = {**TEXTEDIT, "element_token": "s0000beef:2", "text": "fixture-user"}
    record = await run_turn(bot, agent, _state_then(("type_text", typed)))
    assert record.approvals() == []
    assert len(driver.tool_calls("type_text")) == 1


@pytest.mark.parametrize(
    "call",
    [
        ("kill_app", {"pid": 502}),
        ("bring_to_front", {"pid": 502}),
        ("click", {**TEXTEDIT, "element_token": "s0000beef:4", "delivery_mode": "foreground"}),
        ("click", {**TEXTEDIT, "element_token": "s0000beef:5"}),
    ],
    ids=["quit", "bring_to_front", "foreground_click", "click_delete"],
)
@pytest.mark.parametrize(("policy", "asks"), [("ask", True), ("allow_all", False)])
async def test_quit_delete_and_foreground_need_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: FakeDriver,
    call: tuple[str, dict[str, Any]],
    policy: str,
    asks: bool,
) -> None:
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver, policy=policy)
    name, _args = call
    record = await run_turn(bot, agent, _state_then(call))
    assert (name in record.approvals()) is asks
    assert (driver.tool_calls(name) == []) is asks


# --- doctor --------------------------------------------------------------------


def _doctor(*args: str) -> Any:
    from sevn.cli import app
    from typer.testing import CliRunner

    return CliRunner().invoke(app, ["doctor", *args])


def _doctor_json(home: Path, monkeypatch: pytest.MonkeyPatch, toml: str) -> dict[str, Any]:
    arm_configured(monkeypatch, home, toml)
    monkeypatch.setenv("PATH", str(home / "empty-bin"))
    (home / "empty-bin").mkdir(exist_ok=True)
    result = _doctor("--json")
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert isinstance(body, dict)
    return body


def test_doctor_includes_cua_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    body = _doctor_json(tmp_path / "home", monkeypatch, computer_toml(driver))
    report = body["computer_use"]
    assert report["enabled"] is True
    assert report["status"] == "ok"
    assert report["source"] == "user"
    assert report["version"] == VERSION
    assert report["doctor"]["ok"] is True
    assert "binary" in [probe["label"] for probe in report["doctor"]["probes"]]
    assert ["doctor", "--json"] in [argv[:2] for argv in driver.calls()]
    text = _doctor()
    assert text.exit_code == 0, text.output
    assert "computer_use:" in text.stdout


def test_doctor_does_not_run_the_driver_when_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    body = _doctor_json(tmp_path / "home", monkeypatch, computer_toml(driver, host_on=False))
    assert body["computer_use"]["enabled"] is False
    assert body["computer_use"]["status"] == "off"
    assert driver.calls() == []


@pytest.mark.parametrize(("mode", "status"), [("ok", "ok"), ("broken", "unavailable")])
def test_parse_doctor(driver: FakeDriver, mode: str, status: str) -> None:
    from sevn.computer.cua_daemon import parse_doctor, run_driver

    driver.configure(doctor=mode)
    _, output = asyncio.run(run_driver(driver.path, "doctor", "--json"))
    report = parse_doctor(json.loads(output))
    assert report.status == status
    assert ("X11 display: cannot connect" in report.message) is (mode == "broken")


def test_doctor_reads_macos_permissions_from_a_running_daemon_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """The driver's doctor has no permission check, and asking without a daemon opens its app."""
    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: "darwin")
    driver.configure(granted=False)
    home = tmp_path / "home"
    report = _doctor_json(home, monkeypatch, computer_toml(driver))["computer_use"]
    assert report["status"] == "ok"
    assert "permissions" not in [argv[0] for argv in driver.calls()]

    driver.user_serve()
    report = _doctor_json(home, monkeypatch, computer_toml(driver))["computer_use"]
    assert report["status"] == "permission_denied"
    assert "Accessibility and Screen Recording" in report["message"]
    assert ["permissions", "status", "--json"] in driver.calls()

    driver.configure(granted=True)
    report = _doctor_json(home, monkeypatch, computer_toml(driver))["computer_use"]
    assert report["status"] == "ok"


def test_permission_denied_vs_driver_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """``permission_denied`` and ``not_installed`` are distinct in doctor and for the bot."""
    from sevn.computer.errors import ComputerError
    from sevn.computer.toolset import check_driver
    from sevn.config import Settings

    def refusal() -> ComputerError:
        with pytest.raises(ComputerError) as excinfo:
            asyncio.run(check_driver(Settings.load()))
        return excinfo.value

    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: "darwin")
    home = tmp_path / "home"
    driver.configure(granted=False)
    driver.user_serve()
    toml = computer_toml(driver)
    body = _doctor_json(home, monkeypatch, toml)
    assert body["computer_use"]["status"] == "permission_denied"
    denied = refusal()
    assert denied.code == "permission_denied"
    assert "Accessibility" in denied.message

    missing = tmp_path / "nowhere" / "cua-driver"
    body = _doctor_json(home, monkeypatch, toml.replace(str(driver.path), str(missing)))
    assert body["computer_use"]["status"] == "not_installed"
    absent = refusal()
    assert absent.code == "not_installed"
    assert str(missing) in absent.message

    driver.configure(granted=True, doctor="broken")
    body = _doctor_json(home, monkeypatch, toml)
    assert body["computer_use"]["status"] == "unavailable"
    assert refusal().code == "driver_unavailable"

    driver.configure(doctor="ok")
    asyncio.run(check_driver(Settings.load()))


async def test_bot_is_told_about_a_missing_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    monkeypatch.setattr("sevn.computer.caps.host_platform", lambda: "darwin")
    driver.configure(granted=False)
    bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
    record = await run_turn(bot, agent, [SEARCH])
    assert "list_windows" not in record.offered()
    assert "lacks the Accessibility and Screen Recording permission" in record.instructions()


# --- K-MIG (the W4 part of 0017_browser_computer) ----------------------------


def test_upgrade_from_previous_head_adds_computer_tables(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    path = tmp_path / "previous.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "0016_routines")
    with sqlite3.connect(path) as db:
        db.execute("""
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'ask', 'bots/fixture', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """)
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT id, computer_use FROM bots").fetchone()
        columns = {item[1] for item in db.execute("PRAGMA table_info(computer_actions)")}
    assert row == ("bot_fixture", 0)
    assert {
        "id",
        "bot_id",
        "agent_id",
        "tool",
        "target_app",
        "target_window",
        "args_redacted",
        "result_status",
        "at",
    } <= columns


# --- live gates ----------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(sys.platform != "darwin", reason="gate macos-cua-tcc runs on macOS")
async def test_live_cua_snapshot_finder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate ``macos-cua-tcc``: a bot finds a Finder window and reads its elements."""
    folder = tmp_path / f"sevn-gate-{secrets.token_hex(4)}"
    folder.mkdir()
    async with live_computer(tmp_path / "home", monkeypatch) as call:
        opened = ["open", "-g", "-a", "Finder", str(folder)]
        await asyncio.to_thread(subprocess.run, opened, check=True, timeout=30)

        async def finder() -> dict[str, Any] | None:
            rows = (await call("list_windows", {}))["windows"]
            return next((row for row in rows if folder.name in str(row["title"])), None)

        window = await eventually(finder)
        assert window is not None, f"cua-driver does not list the Finder window {folder.name}"
        assert window["app_name"] == "Finder"
        target = {"pid": window["pid"], "window_id": window["window_id"]}
        state = await call("get_window_state", {**target, "tree_format": "both"})
    assert state["window_id"] == window["window_id"]
    roles = {element["role"] for element in state["elements"]}
    assert any(role.startswith("AX") for role in roles), roles
    assert state["tree_markdown"]


@pytest.mark.live
@pytest.mark.session_bus
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="gate linux-xvfb-cua is Linux")
async def test_live_cua_xvfb_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate ``linux-xvfb-cua``: on Xvfb, a bot lists and photographs an xterm."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("no DISPLAY: start Xvfb :99 and export DISPLAY=:99")
    xterm_path = shutil.which("xterm")
    if xterm_path is None:
        pytest.skip("xterm must be installed")
    title = f"sevn-xvfb-{secrets.token_hex(4)}"
    xterm = await asyncio.create_subprocess_exec(xterm_path, "-title", title, "-e", "sleep", "60")
    try:
        async with live_computer(tmp_path / "home", monkeypatch) as call:

            async def listed() -> dict[str, Any] | None:
                rows = (await call("list_windows", {}))["windows"]
                return next((row for row in rows if title in str(row["title"])), None)

            window = await eventually(listed)
            assert window is not None, "cua-driver does not list the xterm window"
            target = {"pid": window["pid"] or xterm.pid, "window_id": window["window_id"]}
            # xterm has no accessibility tree, so the snapshot's screenshot is the proof.
            state = await call("get_window_state", {**target, "include_screenshot": True})
            assert state["window_id"] == window["window_id"]
            width, height = png_size(call.images)
            assert width > 100, (width, height)
            assert height > 100, (width, height)
    finally:
        xterm.terminate()
        await asyncio.wait_for(xterm.wait(), timeout=10)
