"""Text a bot types into a password field is stored and sent nowhere (plan 0060 D11, K-CANARY).

sevn cannot know this text as a secret: no handle or registry names it. It must still stay
out of the database, the logs and every frame, also while the turn waits for approval.
"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_claude import FakeClaudeClient
from support.bridge import bridge_client
from support.canary import Canary, canary
from support.chat import fetch_all, mint_id, ok, poll_rows, request
from support.claude_turn import computer_call
from support.computer import SEARCH, TEXTEDIT, ComputerHost, computer_host, places_holding
from support.cua import FakeDriver, fake_driver

# The requests to the model that wrote the text: the run sends the model its own call back
# as history. That capture is the model endpoint, not a store, a log or a frame.
MODEL = ("function_model",)


@pytest.fixture
def driver(tmp_path: Path) -> Any:
    fake = fake_driver(tmp_path / "driver")
    yield fake
    fake.cleanup()


def _typing(text: str) -> dict[str, Any]:
    return {**TEXTEDIT, "element_token": "s0000beef:3", "text": text}


def _assert_kept_out(
    host: ComputerHost, probe: Canary, text: str, skip: tuple[str, ...] = ()
) -> None:
    assert places_holding(host.home, text) == []
    probe.assert_absent(text, skip=skip)


async def _waiting_card(host: ComputerHost) -> dict[str, Any]:
    sql = "SELECT id FROM pending_requests WHERE status='waiting'"
    await poll_rows(host.home, sql, (), bool)
    [card] = host.cards("waiting")
    assert card["payload"]["args"]["text"] == "«withheld»"
    return card


def _script_turn(text: str) -> None:
    """The model snapshots the window, types ``text`` into the password field, and stops."""
    from fakes.models import function_model
    from sevn.runtime.models import use_model

    steps = [SEARCH, ("get_window_state", TEXTEDIT), ("type_text", _typing(text))]
    script = [[{"kind": "tool", "name": name, "args": args}] for name, args in steps]
    use_model(function_model([*script, [{"kind": "text", "text": "done"}]]))


async def _send(host: ComputerHost) -> None:
    params = {"bot_id": host.bot.id, "text": "sign in", "op_id": mint_id("op_")}
    frame, _ = await request(host.client, "messages.send", params)
    ok(frame)


async def _turn_is(host: ComputerHost, status: str) -> None:
    await poll_rows(host.home, "SELECT id FROM turns WHERE status=?", (status,), bool)


async def test_pydantic_ai_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """The waiting turn is stored without the text, and still types it once approved."""
    text = secrets.token_hex(16)
    _script_turn(text)
    async with computer_host(tmp_path, monkeypatch, driver, running_turn=False) as host:
        with canary() as probe:
            await _send(host)
            card = await _waiting_card(host)
            await _turn_is(host, "waiting")
            assert driver.tool_calls("type_text") == []
            _assert_kept_out(host, probe, text, MODEL)

            await host.answer(card, "approve")
            await _turn_is(host, "done")
            [call] = driver.tool_calls("type_text")
            assert call["args"]["text"] == text
            _assert_kept_out(host, probe, text, MODEL)
        stored = fetch_all(host.home, "SELECT model_messages FROM turns")
        assert any("withheld" in str(row["model_messages"]) for row in stored)


async def test_pydantic_ai_turn_without_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """``allow_all`` types at once; the call is still announced and stored without the text."""
    text = secrets.token_hex(16)
    _script_turn(text)
    async with computer_host(
        tmp_path, monkeypatch, driver, policy="allow_all", running_turn=False
    ) as host:
        with canary() as probe:
            await _send(host)
            await _turn_is(host, "done")
            [call] = driver.tool_calls("type_text")
            assert call["args"]["text"] == text
            _assert_kept_out(host, probe, text, MODEL)


@pytest.mark.parametrize("policy", ["ask", "allow_all"])
async def test_claude_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver, policy: str
) -> None:
    """A whole worker turn: Claude announces each call, text included, before sevn checks it."""
    from sevn.runtime.runtimes.claude import use_client

    text = secrets.token_hex(16)
    fake = FakeClaudeClient(
        [
            computer_call("get_window_state", TEXTEDIT),
            computer_call("type_text", _typing(text)),
            {"type": "result", "usage": {}},
        ]
    )
    monkeypatch.setattr("sevn.runtime.runtimes.claude._installed", None)
    use_client(fake)  # the worker reads it when it is built
    options = {"runtime": "claude", "access": "full", "policy": policy, "running_turn": False}
    async with computer_host(tmp_path, monkeypatch, driver, **options) as host:
        with canary() as probe:
            await _send(host)
            if policy == "ask":
                card = await _waiting_card(host)
                _assert_kept_out(host, probe, text)
                await host.answer(card, "approve")
            await _turn_is(host, "done")
            [call] = driver.tool_calls("type_text")
            assert call["args"]["text"] == text
            _assert_kept_out(host, probe, text)
            row = host.actions()[-1]
            assert (row["tool"], row["result_status"]) == ("type_text", "ok")
            assert "«withheld»" in row["args_redacted"]


async def test_bridged_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    text = secrets.token_hex(16)
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        with canary() as probe:
            await bridge.call("get_window_state", TEXTEDIT)
            typing = asyncio.create_task(bridge.call("type_text", _typing(text)))
            card = await _waiting_card(host)
            _assert_kept_out(host, probe, text)
            await host.answer(card, "approve")
            failed, answer = await typing
            assert not failed, answer
            [call] = driver.tool_calls("type_text")
            assert call["args"]["text"] == text
            _assert_kept_out(host, probe, text)


async def test_field_sevn_has_not_seen_counts_as_a_password_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: FakeDriver
) -> None:
    """No snapshot and no token: the call asks first, and its text is stored nowhere."""
    text = secrets.token_hex(16)
    async with (
        computer_host(tmp_path, monkeypatch, driver) as host,
        bridge_client(host) as bridge,
    ):
        with canary() as probe:
            typing = asyncio.create_task(bridge.call("type_text", {"pid": 502, "text": text}))
            card = await _waiting_card(host)
            assert "cannot identify" in card["payload"]["args"]["reason"]
            await host.answer(card, "deny")
            failed, answer = await typing
            assert failed
            assert answer["error"] == "approval_denied"
            assert driver.tool_calls("type_text") == []
            _assert_kept_out(host, probe, text)
