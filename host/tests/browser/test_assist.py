"""Assist: the user takes over the bot's browser (plan 0060 D6, W3).

``browser.assist(reason)`` emits a ``sevn.AssistCard`` surface, switches the
bot's live view to interactive, and waits for **Done** (``browser.assist.done``)
or 30 minutes (``assist_timeout``). In a routine run it answers
``assist_unavailable`` at once. Client input (``browser.input``) maps to CDP
``Input.dispatch*`` / ``Input.insertText``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_cdp import FakeCDPServer
from support.botcore import arm_configured, upgrade_home
from support.browser import browser_tools
from support.chat import (
    connected,
    error_body,
    fetch_all,
    insert_job,
    insert_turn,
    load_modules,
    mint_id,
    ok,
    request,
)


async def _turn(home: Path, *, origin: str = "user") -> tuple[Any, Any, str]:
    """A bot, an agent and a running turn whose job came from ``origin``."""
    import sqlite3

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    bot = await BotService().create("Assist fixture")
    agent = await AgentService().spawn(bot.id)
    job_id = await insert_job(
        home, bot_id=bot.id, agent_id=agent.id, text="log in", status="started"
    )
    if origin != "user":
        with sqlite3.connect(home / "sevn.db") as db:
            db.execute("UPDATE jobs SET origin=? WHERE id=?", (origin, job_id))
    turn_id = await insert_turn(
        home, agent_id=agent.id, thread_id=agent.thread_id, job_id=job_id, status="running"
    )
    return bot, agent, turn_id


def _tools(bot_id: str, agent_id: str, turn_id: str) -> dict[str, Any]:
    from sevn.browser.tools import browser_toolset
    from sevn.tools.registry import TurnDeps

    made = browser_toolset(TurnDeps(bot_id=bot_id, agent_id=agent_id, turn_id=turn_id))
    assert isinstance(made, dict)
    return made


def _assist_surfaces(home: Path, agent_id: str) -> list[str]:
    rows = fetch_all(home, "SELECT state FROM ui_surfaces WHERE agent_id=?", (agent_id,))
    return [row["state"] for row in rows if "sevn.AssistCard" in row["state"]]


async def _wait_pending(bot_id: str, timeout_s: float = 5.0) -> Any:
    from sevn.browser.assist import pending_assists

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        found = pending_assists(bot_id)
        if found:
            return found[0]
        await asyncio.sleep(0.05)
    raise AssertionError("no pending assist")


def test_assist_timeout_default_is_thirty_minutes() -> None:
    from sevn.browser.assist import ASSIST_TIMEOUT_S

    assert ASSIST_TIMEOUT_S == 30 * 60


async def test_assist_emits_card_and_waits_for_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.browser.assist import is_interactive

    load_modules("sevn.api.browser")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot, agent, turn_id = await _turn(tmp_path)
        tools = _tools(bot.id, agent.id, turn_id)
        waiting = asyncio.create_task(tools["browser.assist"](reason="Log in to 127.0.0.1"))
        try:
            pending = await _wait_pending(bot.id)
            assert pending.reason == "Log in to 127.0.0.1"
            assert pending.assist_id
            [state] = _assist_surfaces(tmp_path, agent.id)
            assert "Log in to 127.0.0.1" in state
            # The web app keys its "Open browser view" button on this prefix.
            [surface] = fetch_all(
                tmp_path, "SELECT id FROM ui_surfaces WHERE agent_id=?", (agent.id,)
            )
            assert surface["id"] == f"browser-assist-{pending.assist_id}"
            assert is_interactive(bot.id) is True
            await asyncio.sleep(0.2)
            assert not waiting.done(), "assist must wait for the user"
            res, _frames = await request(
                client,
                "browser.assist.done",
                {"assist_id": pending.assist_id, "op_id": mint_id("op_")},
            )
            assert ok(res)["done"] is True
            result = await asyncio.wait_for(waiting, timeout=5)
        finally:
            waiting.cancel()
        assert result == {"done": True}
        assert is_interactive(bot.id) is False
        from sevn.browser.assist import pending_assists

        assert pending_assists(bot.id) == []


async def test_assist_done_with_unknown_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.api.browser")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        res, _frames = await request(
            client, "browser.assist.done", {"assist_id": "asst_missing", "op_id": mint_id("op_")}
        )
        assert error_body(res)["code"] == "not_found"


async def test_assist_unavailable_in_routine_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.browser.assist import is_interactive, pending_assists

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot, agent, turn_id = await _turn(tmp_path, origin="routine")
    result = await asyncio.wait_for(
        _tools(bot.id, agent.id, turn_id)["browser.assist"](reason="Solve the CAPTCHA"),
        timeout=2,
    )
    assert result["error"] == "assist_unavailable"
    assert result["message"]
    assert _assist_surfaces(tmp_path, agent.id) == []
    assert pending_assists(bot.id) == []
    assert is_interactive(bot.id) is False


async def test_assist_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sevn.browser.assist as assist

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    monkeypatch.setattr(assist, "ASSIST_TIMEOUT_S", 0.3)
    bot, agent, turn_id = await _turn(tmp_path)
    result = await asyncio.wait_for(
        _tools(bot.id, agent.id, turn_id)["browser.assist"](reason="Log in to fixture"),
        timeout=5,
    )
    assert result["error"] == "assist_timeout"
    assert assist.pending_assists(bot.id) == []
    assert assist.is_interactive(bot.id) is False


@pytest.mark.parametrize(
    ("event", "method", "expected"),
    [
        (
            {"type": "move", "x": 12, "y": 34},
            "Input.dispatchMouseEvent",
            [{"type": "mouseMoved", "x": 12, "y": 34}],
        ),
        (
            {"type": "move", "x": 12, "y": 34, "button": 2},
            "Input.dispatchMouseEvent",
            [
                {
                    "type": "mouseMoved",
                    "x": 12,
                    "y": 34,
                    "button": "right",
                    "buttons": 2,
                }
            ],
        ),
        (
            {"type": "key", "key": "Delete"},
            "Input.dispatchKeyEvent",
            [{"type": "keyDown", "key": "Delete"}, {"type": "keyUp", "key": "Delete"}],
        ),
        (
            {"type": "click", "x": 10, "y": 20},
            "Input.dispatchMouseEvent",
            [
                {"type": "mousePressed", "x": 10, "y": 20, "button": "left", "clickCount": 1},
                {"type": "mouseReleased", "x": 10, "y": 20, "button": "left", "clickCount": 1},
            ],
        ),
        (
            {"type": "down", "x": 10, "y": 20, "button": 0, "clickCount": 2},
            "Input.dispatchMouseEvent",
            [
                {"type": "mousePressed", "x": 10, "y": 20, "button": "left", "clickCount": 2},
            ],
        ),
        (
            {"type": "up", "x": 10, "y": 20, "button": 0, "clickCount": 3},
            "Input.dispatchMouseEvent",
            [
                {"type": "mouseReleased", "x": 10, "y": 20, "button": "left", "clickCount": 3},
            ],
        ),
        (
            {"type": "scroll", "x": 5, "y": 6, "dy": 120},
            "Input.dispatchMouseEvent",
            [{"type": "mouseWheel", "x": 5, "y": 6, "deltaY": 120}],
        ),
        (
            {"type": "key", "key": "Enter"},
            "Input.dispatchKeyEvent",
            [{"type": "keyDown", "key": "Enter"}, {"type": "keyUp", "key": "Enter"}],
        ),
        ({"type": "text", "text": "héllo"}, "Input.insertText", [{"text": "héllo"}]),
    ],
)
async def test_input_events_dispatch_to_cdp(
    fake_cdp: FakeCDPServer,
    event: dict[str, Any],
    method: str,
    expected: list[dict[str, Any]],
) -> None:
    from sevn.browser.assist import dispatch_input
    from sevn.browser.cdp import CDPConnection, CDPSession

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await dispatch_input(CDPSession(conn, "S1", target_id="t1"), event)
        sent = fake_cdp.sent(method)
        assert len(sent) == len(expected)
        for message, want in zip(sent, expected, strict=True):
            assert message["sessionId"] == "S1"
            for key, value in want.items():
                assert message["params"][key] == value, (key, message["params"])
    finally:
        await conn.close()


@pytest.mark.parametrize(
    "event",
    [
        {"type": "teleport", "x": 1, "y": 1},
        {"type": "click"},
        {"type": "click", "x": "1", "y": 2},
        {"type": "down", "x": 1, "y": 2, "clickCount": 4},
        {"type": "up", "x": 1, "y": 2, "clickCount": "2"},
        {"type": "key"},
        {"type": "text", "text": 5},
    ],
)
async def test_invalid_input_events_are_refused(
    fake_cdp: FakeCDPServer, event: dict[str, Any]
) -> None:
    from sevn.browser.assist import dispatch_input
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.errors import BrowserError

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        with pytest.raises(BrowserError) as excinfo:
            await dispatch_input(CDPSession(conn, "S1"), event)
        assert excinfo.value.code == "invalid_params"
        assert not [m for m in fake_cdp.received if str(m.get("method", "")).startswith("Input.")]
    finally:
        await conn.close()


async def test_browser_input_is_refused_while_not_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Input reaches a bot's browser only in interactive mode (assist or take control)."""
    load_modules("sevn.api.browser")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        from sevn.domain.bots import BotService

        bot = await BotService().create("Read-only view")
        res, _frames = await request(
            client,
            "browser.input",
            {"bot_id": bot.id, "type": "click", "x": 1, "y": 1},
        )
        assert error_body(res)["code"] == "not_interactive"


async def test_assist_tool_is_registered_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.bots import BotService
    from sevn.tools.registry import register_feature_tools, toolsets_for

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    register_feature_tools()
    bot = await BotService().create("Deferred assist")
    [browser] = [item for item in toolsets_for(bot) if item.name == "browser"]
    assert {"browser.assist", "browser.fill_secret"} <= browser.deferred
    assert set(browser_tools(bot.id, "agent_unused")) >= {"browser.assist", "browser.fill_secret"}


async def test_screen_text_and_paste_support_64k(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.assist import dispatch_input
    from sevn.browser.cdp import CDPConnection, CDPSession

    payload = "x" * (64 * 1024)
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await dispatch_input(CDPSession(conn, "S1"), {"type": "text", "text": payload})
        sent = fake_cdp.sent("Input.insertText")
        assert len(sent) == 1
        assert len(sent[0]["params"]["text"]) == 64 * 1024
    finally:
        await conn.close()
