"""Driver tools on the sevn MCP bridge, for Codex and ACP agents (plan 0060 D10, D11).

These agents give up on a slow MCP answer, so a risky call returns ``approval_required``
while its card stays open, and the repeated call picks up the decision.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import pytest
from support.bridge import bridge_client
from support.computer import TEXTEDIT, computer_host, set_bot_column
from support.cua import FakeDriver, fake_driver

PASSWORD = {**TEXTEDIT, "element_token": "s0000beef:3"}
BUTTON = {**TEXTEDIT, "element_token": "s0000beef:4"}


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver")
    yield fake
    fake.cleanup()


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge holds a risky call for 40 s before it answers ``approval_required``."""
    monkeypatch.setattr("sevn.computer.approvals._WAIT_S", 0.3)


async def test_tools_offered_with_both_switches_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        names = await bridge.names()
        assert {"list_windows", "get_window_state", "click", "type_text", "kill_app"} <= names
        assert names.isdisjoint({"run_script", "clipboard_read"})
        failed, _ = await bridge.call("run_script", {"script": "x"})
        assert failed
        assert driver.tool_calls() == []


@pytest.mark.parametrize(("bot_on", "host_on"), [(True, False), (False, True), (False, False)])
async def test_tools_absent_with_a_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, bot_on: bool, host_on: bool
) -> None:
    async with (
        computer_host(tmp_path, monkeypatch, driver, bot_on=bot_on, host_on=host_on) as host,
        bridge_client(host) as bridge,
    ):
        names = await bridge.names()
        assert "read_file" in names, "the bridge itself works"
        assert names.isdisjoint({"list_windows", "get_window_state", "click", "type_text"})
        failed, answer = await bridge.call("click", BUTTON)
        assert failed
        assert answer["error"] == "disabled"
        assert driver.calls() == [], "a switched-off host must not start cua-driver"
        assert host.actions() == []


async def test_switch_turned_off_mid_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        assert (await bridge.call("list_windows"))[0] is False
        set_bot_column(host.home, host.bot.id, "computer_use", 0)
        assert "list_windows" not in await bridge.names()
        failed, answer = await bridge.call("list_windows")
        assert failed
        assert answer["error"] == "disabled"
        assert len(driver.tool_calls()) == 1


async def test_one_approval_covers_exactly_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    typed = {**PASSWORD, "text": "hunter-fixture"}
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        await bridge.call("get_window_state", TEXTEDIT)
        for _ in range(2):
            failed, answer = await bridge.call("type_text", typed)
            assert failed
            assert answer["error"] == "approval_required"
        [card] = host.cards("waiting")
        assert card["payload"]["name"] == "type_text"
        assert card["payload"]["args"]["reason"] == "types into a password field"

        await host.answer(card, "approve")
        # Another text is another action: the approval is not for it.
        failed, answer = await bridge.call("type_text", {**PASSWORD, "text": "other"})
        assert failed
        assert answer["error"] == "approval_required"
        assert driver.tool_calls("type_text") == []

        failed, answer = await bridge.call("type_text", typed)
        assert not failed, answer
        assert [call["args"]["text"] for call in driver.tool_calls("type_text")] == [typed["text"]]

        failed, answer = await bridge.call("type_text", typed)
        assert failed
        assert answer["error"] == "approval_required"
        assert len(driver.tool_calls("type_text")) == 1


async def test_denied_call_never_reaches_the_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        await bridge.call("kill_app", {"pid": 502})
        [card] = host.cards("waiting")
        await host.answer(card, "deny")
        failed, answer = await bridge.call("kill_app", {"pid": 502})
        assert failed
        assert answer["error"] == "approval_denied"
        assert driver.tool_calls("kill_app") == []
        assert host.actions() == []


async def test_cards_left_open_expire_with_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    from sevn.computer.approvals import end_turn

    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        await bridge.call("kill_app", {"pid": 502})
        assert len(host.cards("waiting")) == 1
        await end_turn(host.turn_id)
        assert host.cards("waiting") == []
        assert driver.tool_calls("kill_app") == []


async def test_failed_call_withholds_the_driver_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """Pydantic AI and the bridge share run_action: neither passes the driver's text on."""
    from sevn.computer.mcp_filter import NOTICE

    typed = secrets.token_urlsafe(18)
    driver.configure(fail=["type_text"], fail_text=f"could not insert {typed!r} into 'Login'")
    async with (
        computer_host(tmp_path, monkeypatch, driver, policy="allow_all") as host,
        bridge_client(host) as bridge,
    ):
        failed, answer = await bridge.call("type_text", {**BUTTON, "text": typed})
        assert failed
        assert answer == {"error": "action_failed", "message": NOTICE}
        assert typed not in json.dumps(answer)
        assert [row["result_status"] for row in host.actions()] == ["error"]


async def test_every_call_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    driver.configure(fail=["press_key"])
    async with (
        computer_host(tmp_path, monkeypatch, driver, policy="allow_all") as host,
        bridge_client(host) as bridge,
    ):
        for tool, args in (
            ("list_windows", {}),
            ("get_window_state", TEXTEDIT),
            ("click", BUTTON),
            ("press_key", {"pid": 502, "key": "return"}),
            ("kill_app", {"pid": 502}),
        ):
            await bridge.call(tool, args)
        reached = [call["tool"] for call in driver.tool_calls()]
        assert reached == ["list_windows", "get_window_state", "click", "press_key", "kill_app"]
        rows = host.actions()
        assert [row["tool"] for row in rows] == reached
        assert [row["result_status"] for row in rows] == ["ok", "ok", "ok", "error", "ok"]
        assert {row["agent_id"] for row in rows} == {host.agent.id}
        assert rows[2]["target_app"] == "TextEdit"
        assert [event["tool"] for event in host.action_events()] == reached
