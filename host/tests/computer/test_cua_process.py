"""What every ``cua-driver`` process gets and how it ends (plan 0060 D8, D9, D13)."""

from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path
from typing import Any

import pytest
from support.claude_turn import claude_turn, computer_call
from support.computer import SEARCH, computer_bot, computer_host, eventually, run_turn
from support.cua import FakeDriver, alive, fake_driver

_HOST = """
import asyncio, sys
from pathlib import Path
from sevn.computer.cua_daemon import CuaDaemon

async def main() -> None:
    daemon = CuaDaemon(Path(sys.argv[1]), idle_stop=600)
    await daemon.ensure_started()
    print("started", flush=True)
    await asyncio.sleep(600)

asyncio.run(main())
"""


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver")
    yield fake
    fake.cleanup()


async def test_driver_stops_when_the_host_is_killed(driver: FakeDriver) -> None:
    """SIGKILL leaves the host no chance to stop the daemon itself."""
    host = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HOST,
        str(driver.path),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert host.stdout is not None
        line = await asyncio.wait_for(host.stdout.readline(), timeout=10)
        assert line.strip() == b"started"
        pid = driver.serve_pid()
        assert pid is not None
        # The guard starts next to the daemon; an orphan is only possible once both run.
        await asyncio.sleep(1)
        assert alive(pid)
    finally:
        host.kill()
        await asyncio.wait_for(host.wait(), timeout=10)
        if host.stdout is not None:
            host.stdout.feed_eof()

    async def gone() -> bool:
        return not alive(pid)

    await eventually(gone)
    assert not alive(pid)


@pytest.mark.parametrize("runtime", ["pydantic_ai", "claude"])
async def test_driver_environment_has_no_keys_and_no_wayland_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, runtime: str
) -> None:
    """Also for the copy Claude Code starts. The user's own opt-in does not reach sevn's."""
    keys = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "SEVN_TEST_TOKEN")
    for name in keys:
        monkeypatch.setenv(name, secrets.token_urlsafe(16))
    monkeypatch.setenv("CUA_DRIVER_RS_ENABLE_WAYLAND", "1")
    monkeypatch.setenv("CUA_DRIVER_RS_TELEMETRY_ENABLED", "1")
    if runtime == "claude":
        options = {"runtime": "claude", "access": "full"}
        async with computer_host(tmp_path, monkeypatch, driver, **options) as host:
            fake = await claude_turn(host, [computer_call("list_windows")])
            assert not fake.tool_results[0]["is_error"]
    else:
        bot, agent = await computer_bot(tmp_path, monkeypatch, driver)
        await run_turn(bot, agent, [SEARCH, ("list_windows", {})])
    assert driver.tool_calls("list_windows")
    started = driver.environments()
    assert {"serve", "mcp", "doctor", "status"} <= {entry["argv"][0] for entry in started}
    for entry in started:
        command = entry["argv"][0]
        assert entry["cua_env"]["CUA_DRIVER_RS_ENABLE_WAYLAND"] == "0", command
        assert entry["cua_env"]["CUA_DRIVER_RS_TELEMETRY_ENABLED"] == "0", command
        assert "HOME" in entry["env"], command
        assert set(entry["env"]).isdisjoint(keys), command
        assert not [name for name in entry["env"] if name.startswith("SEVN_")], command
