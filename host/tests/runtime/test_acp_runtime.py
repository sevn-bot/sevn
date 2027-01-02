"""OpenCode and generic ACP behavior over a fake SDK process."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from support.chat import connected, mint_id
from support.repo import repo_root

FAKE = repo_root() / "host/tests/fakes/fake_acp_agent.py"


def _traffic(log: Path, method: str) -> list[dict]:
    return [
        row
        for line in log.read_text().splitlines()
        if (row := json.loads(line))["method"] == method
    ]


@asynccontextmanager
async def _case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, generic: bool = False):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.runtimes.acp import AcpRuntime

    log = tmp_path / "fake-acp.jsonl"
    command = (sys.executable, str(FAKE), str(log))
    name = "acp:fixture" if generic else "opencode"
    if generic:
        monkeypatch.setenv(
            "SEVN_RUNTIMES__ACP__AGENTS",
            json.dumps(
                {"fixture": {"command": command[0], "args": list(command[1:]), "env_refs": {}}}
            ),
        )
    async with connected(tmp_path, monkeypatch) as (host, _):
        bots = BotService()
        bot = await bots.create("ACP lane", runtime=name, access="full")
        bot, _changed = await bots.update(bot.id, network="on", fields={"network"})
        agent = await AgentService().spawn(bot.id)
        runtime = AcpRuntime(hub=host.hub, **({} if generic else {"command": command}))
        try:
            yield runtime, bot, agent, log
        finally:
            await runtime.close(agent.id)


async def _events(runtime: object, bot: object, agent: object, text: str, *, deadline: int = 5):
    from sevn.runtime.base import TurnContext

    await runtime.open(agent)
    context = TurnContext(agent=agent, bot=bot, text=text, turn_id=mint_id("turn_"))
    async with asyncio.timeout(deadline):
        async for event in runtime.run_turn(context):
            yield event


async def test_session_new_passes_mcp_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log):
        assert [event async for event in _events(runtime, bot, agent, "hello")]
        servers = _traffic(log, "session/new")[0]["mcp_servers"]
        bridge = next(server for server in servers if server["name"] == "sevn")
        assert bridge["url"].startswith("http://127.0.0.1:")
        assert bridge["has_bearer"] is True


async def _approve(runtime: object, bot: object, agent: object, log: Path) -> None:
    from sevn.runtime.base import PendingAnswer

    async for event in _events(runtime, bot, agent, "approval"):
        if event.kind == "permission_request":
            assert event.request_id
            await runtime.answer(event.request_id, PendingAnswer(decision="approve"))
    outcome = _traffic(log, "permission-result")[0]["outcome"]["outcome"]
    assert outcome["outcome"] == "selected"
    assert outcome["option_id"] == "ok"


async def test_permission_request_maps_to_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as case:
        await _approve(*case)


async def test_idle_stops_process_and_resume_loads_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log):
        events = [event async for event in _events(runtime, bot, agent, "hello")]
        session = next(event.session_ref for event in events if event.kind == "session_bound")
        assert session
        pid = _traffic(log, "session/new")[0]["pid"]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        resumed = agent.model_copy(update={"runtime_session_ref": session})
        assert [event async for event in _events(runtime, bot, resumed, "continue")]
        loaded = _traffic(log, "session/load")[-1]
        assert loaded["session_id"] == session and loaded["pid"] != pid


async def test_steer_cancels_and_reprompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log):
        sent = False
        async for event in _events(runtime, bot, agent, "hold"):
            if event.kind == "text_delta" and not sent:
                sent = True
                await runtime.steer(agent.id, "steer in the new direction")
        assert _traffic(log, "session/cancel")
        prompts = _traffic(log, "session/prompt")
        assert len(prompts) == 2 and "steer in the new direction" in prompts[1]["text"]


async def test_reply_keeps_words_and_loses_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.secrets.registry import register

    secret = secrets.token_urlsafe(24)
    register("fixture", secret)
    words = "a risk-management-strategy-draft, Bearer authentication is standard"
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, _):
        prompt = f"<<{words} {secret}>>"
        events = [event async for event in _events(runtime, bot, agent, prompt)]
    for kind in ("text_delta", "thinking_delta"):
        assert [event.text for event in events if event.kind == kind] == [
            f"{words} «redacted:fixture»"
        ]


async def test_generic_acp_agent_from_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch, generic=True) as case:
        await _approve(*case)
        servers = _traffic(case[-1], "session/new")[0]["mcp_servers"]
        assert any(server["name"] == "sevn" and server["has_bearer"] for server in servers)


@pytest.mark.parametrize(("access", "network"), [("workspace", "on"), ("full", "off")])
async def test_restricted_acp_refuses_to_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str, network: str
):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.errors import TurnError
    from sevn.runtime.runtimes.acp import AcpRuntime

    log = tmp_path / "should-not-launch.jsonl"
    async with connected(tmp_path, monkeypatch) as (host, _):
        bots = BotService()
        bot = await bots.create("Restricted ACP", runtime="opencode", access=access)
        await bots.update(bot.id, network=network, fields={"network"})
        agent = await AgentService().spawn(bot.id)
        runtime = AcpRuntime(hub=host.hub, command=(sys.executable, str(FAKE), str(log)))
        with pytest.raises(TurnError, match="requires full access and network on"):
            await runtime.open(agent)
        assert not log.exists()


@pytest.mark.live
async def test_live_opencode_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.runtimes.acp import AcpRuntime

    async with connected(tmp_path, monkeypatch) as (host, _):
        bots = BotService()
        bot = await bots.create("OpenCode live proof", runtime="opencode", access="full")
        bot, _changed = await bots.update(bot.id, network="on", fields={"network"})
        agent = await AgentService().spawn(bot.id)
        runtime = AcpRuntime(hub=host.hub)
        try:
            events = [
                event
                async for event in _events(
                    runtime, bot, agent, "Reply with the word ping.", deadline=90
                )
            ]
            assert any(
                event.kind == "text_delta" and "ping" in event.text.lower() for event in events
            )
            assert events[-1].kind == "turn_finished"
        finally:
            await runtime.close(agent.id)
