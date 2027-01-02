"""Claude Code's own driver calls: permission, switches, log, redaction (plan 0060 D10, D11).

Claude starts ``cua-driver mcp`` itself, so sevn only meets its calls in the SDK callbacks.
``FakeClaudeClient`` runs those callbacks and the real MCP entry in the CLI's order, with
the user's own Claude settings allowing every tool.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

import pytest
from support.claude_turn import claude_turn, computer_call
from support.computer import TEXTEDIT, computer_host, computer_toml, set_bot_column
from support.cua import FakeDriver, fake_driver

PASSWORD = {**TEXTEDIT, "element_token": "s0000beef:3"}
BUTTON = {**TEXTEDIT, "element_token": "s0000beef:4"}
CLAUDE = {"runtime": "claude", "access": "full"}


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver")
    yield fake
    fake.cleanup()


def _reached(driver: FakeDriver) -> list[str]:
    return [call["tool"] for call in driver.tool_calls()]


async def test_every_call_asks_sevn_before_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """Also when the user's Claude settings allow the tool: sevn logs and checks each call."""
    async with computer_host(tmp_path, monkeypatch, driver, **CLAUDE) as host:
        fake = await claude_turn(
            host, [computer_call("get_window_state", TEXTEDIT), computer_call("click", BUTTON)]
        )
        assert fake.permission_results == ["approve", "approve"]
        assert host.cards() == [], "neither call is risky"
        assert _reached(driver) == ["get_window_state", "click"]
        rows = [(row["tool"], row["result_status"]) for row in host.actions()]
        assert rows == [("get_window_state", "ok"), ("click", "ok")]
        assert [event["tool"] for event in host.action_events()] == ["get_window_state", "click"]


@pytest.mark.parametrize("tool", ["run_script", "clipboard_read", "not_a_tool"])
async def test_tools_sevn_does_not_offer_are_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, tool: str
) -> None:
    async with computer_host(tmp_path, monkeypatch, driver, policy="allow_all", **CLAUDE) as host:
        args = {"script": "x"} if tool == "run_script" else {}
        fake = await claude_turn(host, [computer_call(tool, args)])
        [result] = fake.tool_results
        assert result["is_error"]
        assert "not available" in result["text"]
        assert _reached(driver) == []
        assert host.actions() == []


@pytest.mark.parametrize("switch", ["bot", "host"])
async def test_switch_turned_off_mid_session_refuses_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, switch: str
) -> None:
    async with computer_host(tmp_path, monkeypatch, driver, policy="allow_all", **CLAUDE) as host:

        def turn_off() -> None:
            if switch == "bot":
                set_bot_column(host.home, host.bot.id, "computer_use", 0)
                return
            toml = computer_toml(driver, host_on=False)
            (host.home / "config.toml").write_text(toml, encoding="utf-8")

        fake = await claude_turn(
            host,
            [
                computer_call("get_window_state", TEXTEDIT),
                computer_call("click", BUTTON, before=turn_off),
            ],
        )
        assert [result["is_error"] for result in fake.tool_results] == [False, True]
        assert _reached(driver) == ["get_window_state"]
        assert [row["tool"] for row in host.actions()] == ["get_window_state"]


async def test_denied_calls_never_reach_the_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    async with computer_host(tmp_path, monkeypatch, driver, **CLAUDE) as host:
        async with host.answering("deny"):
            fake = await claude_turn(
                host,
                [
                    computer_call("get_window_state", TEXTEDIT),
                    computer_call("type_text", {**PASSWORD, "text": "hunter-fixture"}),
                    computer_call("kill_app", {"pid": 502}),
                ],
            )
        assert fake.permission_results == ["approve", "deny", "deny"]
        names = [card["payload"]["name"] for card in host.cards()]
        assert names == ["mcp__cua-driver__type_text", "mcp__cua-driver__kill_app"]
        assert _reached(driver) == ["get_window_state"]
        assert [row["tool"] for row in host.actions()] == ["get_window_state"]


async def test_results_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    from sevn.secrets.registry import register

    value = secrets.token_urlsafe(24)
    driver.configure(
        elements=[{"element_index": 1, "role": "AXTextField", "label": f"Key {value}"}]
    )
    async with computer_host(tmp_path, monkeypatch, driver, **CLAUDE) as host:
        register("canary/claude-gate", value)
        rows = {**TEXTEDIT, "tree_format": "elements"}
        fake = await claude_turn(
            host,
            [computer_call("get_window_state", TEXTEDIT), computer_call("get_window_state", rows)],
        )
        assert len(driver.tool_calls("get_window_state")) == 2
        for result in fake.tool_results:
            assert not result["is_error"]
            assert "«redacted:canary/claude-gate»" in result["text"]
            assert value not in result["text"]


async def test_result_sevn_cannot_check_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    raw = secrets.token_urlsafe(24)
    step = computer_call("get_window_state", TEXTEDIT)
    step["report"] = {"content": [{"type": "a-block-sevn-does-not-know", "data": raw}]}
    async with computer_host(tmp_path, monkeypatch, driver, **CLAUDE) as host:
        fake = await claude_turn(host, [step])
        [result] = fake.tool_results
        assert "withheld" in result["text"]
        assert raw not in result["text"]
        [row] = host.actions()
        assert row["result_status"] == "interrupted", "the turn closes a row left open"


async def test_failed_call_is_logged_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    driver.configure(fail=["click"])
    async with computer_host(tmp_path, monkeypatch, driver, policy="allow_all", **CLAUDE) as host:
        fake = await claude_turn(host, [computer_call("click", BUTTON)])
        assert fake.tool_results[0]["is_error"]
        assert [(row["tool"], row["result_status"]) for row in host.actions()] == [
            ("click", "error")
        ]


async def test_failed_call_withholds_raw_driver_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    raw = secrets.token_urlsafe(24)
    driver.configure(fail=["click"], fail_text=f"click failed: window 'Project {raw}' not found")
    async with computer_host(tmp_path, monkeypatch, driver, policy="allow_all", **CLAUDE) as host:
        fake = await claude_turn(host, [computer_call("click", BUTTON)])
        [result] = fake.tool_results
        assert result["is_error"]
        assert "withheld" in result["text"]
        assert raw not in result["text"]
        assert "no such target" not in result["text"]
        assert [(row["tool"], row["result_status"]) for row in host.actions()] == [
            ("click", "error")
        ]


# --- the bundled CLI ------------------------------------------------------------


@pytest.mark.live
async def test_live_claude_cli_obeys_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """The bundled Claude Code runs the callbacks in the order the fake client assumes.

    It talks to a scripted Messages API on loopback and needs no login.
    """
    from sevn.runtime.installs import bundled_claude_path
    from support.claude_api import ScriptedMessages

    if bundled_claude_path() is None:
        pytest.skip("claude-agent-sdk ships no CLI for this platform")
    for name in list(os.environ):
        if name.startswith(("CLAUDE", "ANTHROPIC")):
            monkeypatch.delenv(name)
    settings = tmp_path / "claude"
    settings.mkdir()
    allowed = {"permissions": {"allow": ["mcp__cua-driver"]}}
    (settings / "settings.json").write_text(json.dumps(allowed), encoding="utf-8")
    text = secrets.token_hex(12)
    script = [
        ("mcp__cua-driver__get_window_state", TEXTEDIT),
        ("mcp__cua-driver__run_script", {"script": "x"}),
        ("mcp__cua-driver__type_text", {**PASSWORD, "text": text}),
        ("mcp__cua-driver__click", BUTTON),
        ("mcp__cua-driver__press_key", {"pid": TEXTEDIT["pid"], "key": "tab"}),
    ]
    raw = secrets.token_urlsafe(24)
    driver.configure(fail=["press_key"], fail_text=f"press_key failed in 'Project {raw}'")
    with ScriptedMessages(script) as api:
        env = {
            "ANTHROPIC_BASE_URL": api.url,
            "ANTHROPIC_API_KEY": "fixture-not-a-key",
            "CLAUDE_CONFIG_DIR": str(settings),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ENABLE_TOOL_SEARCH": "false",
        }
        lines = [f"{name} = {json.dumps(value)}" for name, value in env.items()]
        extra = "\n[runtimes.claude]\nuse_system = false\n\n[runtimes.claude.env]\n"
        async with computer_host(
            tmp_path / "home", monkeypatch, driver, extra=extra + "\n".join(lines), **CLAUDE
        ) as host:
            async with host.answering("deny"):
                await claude_turn(host, [], client=False)
            reached = ["get_window_state", "click", "press_key"]
            assert _reached(driver) == reached
            assert [row["tool"] for row in host.actions()] == reached
            assert [card["payload"]["name"] for card in host.cards()] == [script[2][0]]
    snapshot, denied, typed, clicked, failed = api.results
    assert '"elements"' not in json.dumps(snapshot), "the model sees sevn's filtered result"
    assert denied["is_error"]
    assert typed["is_error"]
    assert not clicked.get("is_error")
    assert failed["is_error"]
    assert raw not in json.dumps(failed), "the model never sees the driver's own error text"
