"""Codex app-server wire behavior, switching, and failover at the worker."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from support.canary import canary
from support.chat import (
    arm_home,
    connected,
    error_body,
    fetch_all,
    load_modules,
    mint_id,
    ok,
    poll_rows,
    request,
)
from support.repo import repo_root

FAKE = repo_root() / "host/tests/fakes/fake_codex_appserver.py"


def _traffic(log: Path, method: str | None) -> list[dict]:
    return [
        row
        for line in log.read_text().splitlines()
        if (row := json.loads(line)).get("method") == method
    ]


@asynccontextmanager
async def _case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.runtimes.codex import CodexRuntime

    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await BotService().create("Codex lane", runtime="codex")
        agent = await AgentService().spawn(bot.id)
        log = tmp_path / "fake-codex.jsonl"
        runtime = CodexRuntime(hub=host.hub, command=(sys.executable, str(FAKE), str(log)))
        try:
            yield runtime, bot, agent, log, client
        finally:
            await runtime.close(agent.id)


async def _events(runtime: object, bot: object, agent: object, text: str):
    from sevn.runtime.base import TurnContext

    await runtime.open(agent)
    context = TurnContext(agent=agent, bot=bot, text=text, turn_id=mint_id("turn_"))
    async with asyncio.timeout(5):
        async for event in runtime.run_turn(context):
            yield event


async def test_thread_per_agent_on_shared_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService

    async with _case(tmp_path, monkeypatch) as (runtime, bot, first, log, _):
        second = await AgentService().spawn(bot.id)
        try:
            for agent in (first, second):
                assert [e.kind async for e in _events(runtime, bot, agent, "hello")]
            starts = _traffic(log, "thread/start")
            turns = _traffic(log, "turn/start")
            assert len(starts) == len(turns) == 2
            assert len({row["pid"] for row in starts}) == 1
            assert len({row["params"]["threadId"] for row in turns}) == 2
        finally:
            await runtime.close(second.id)


async def test_approval_maps_to_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.runtime.base import PendingAnswer

    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log, _):
        async for event in _events(runtime, bot, agent, "approval"):
            if event.kind == "permission_request":
                assert event.request_id
                await runtime.answer(event.request_id, PendingAnswer(decision="approve"))
        replies = [row for row in _traffic(log, None) if str(row.get("id")).startswith("approval-")]
        assert len(replies) == 1
        assert replies[0]["result"]["decision"] == "accept"


async def test_resume_uses_thread_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log, _):
        events = [event async for event in _events(runtime, bot, agent, "hello")]
        recorded = next(event.session_ref for event in events if event.kind == "session_bound")
        assert recorded
        await runtime.close(agent.id)
        resumed = agent.model_copy(update={"runtime_session_ref": recorded})
        assert [event async for event in _events(runtime, bot, resumed, "continue")]
        assert _traffic(log, "thread/resume")[-1]["params"]["threadId"] == recorded


async def test_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log, _):
        async for event in _events(runtime, bot, agent, "hold"):
            if event.kind == "text_delta":
                await runtime.interrupt(agent.id)
        assert _traffic(log, "turn/interrupt")[0]["params"]["turnId"] == "fixture-turn-1"


async def test_steer_targets_the_active_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, log, _):
        async for event in _events(runtime, bot, agent, "hold"):
            if event.kind == "text_delta":
                await runtime.steer(agent.id, "new direction")
        params = _traffic(log, "turn/steer")[0]["params"]
        assert params["expectedTurnId"] == "fixture-turn-1"
        assert params["input"] == [{"type": "text", "text": "new direction"}]


async def test_events_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, _, _):
        events = [event async for event in _events(runtime, bot, agent, "hello")]
        assert [event.text for event in events if event.kind == "text_delta"] == ["fixture reply"]
        assert events[-1].kind == "turn_finished"


async def test_reply_keeps_words_and_loses_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.secrets.registry import register

    secret = secrets.token_urlsafe(24)
    register("fixture", secret)
    words = "a risk-management-strategy-draft, Bearer authentication is standard"
    async with _case(tmp_path, monkeypatch) as (runtime, bot, agent, _, _):
        prompt = f"<<{words} {secret}>>"
        events = [event async for event in _events(runtime, bot, agent, prompt)]
    for kind in ("text_delta", "thinking_delta"):
        assert [event.text for event in events if event.kind == kind] == [
            f"{words} «redacted:fixture»"
        ]


async def test_context_transfer_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.runtime.transfer import build_transfer

    arm_home(monkeypatch, tmp_path)
    with canary() as probe:
        packet = build_transfer(
            messages=["old " * 12000, "recent " * 8500 + probe.value],
            work_steps=["checked draft.txt"],
            instructions="Keep it concise",
        )
        assert len(packet) <= 32_000
        assert "recent" in packet and "old" in packet
        assert packet.index("recent") < packet.index("old") < packet.index("checked draft.txt")
        assert packet.index("checked draft.txt") < packet.index("Keep it concise")
        assert probe.value not in packet
        assert f"«redacted:{probe.name}»" in packet


async def test_switch_runtime_keeps_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    load_modules("sevn.api.agents")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await BotService().create("Original")
        original = await AgentService().spawn(bot.id)
        response, _ = await request(
            client,
            "agents.switch_runtime",
            {"agent_id": original.id, "runtime": "codex", "op_id": mint_id("op_")},
        )
        assert ok(response)["thread_id"] == original.thread_id
        after = await AgentService().get(original.id)
        assert after.thread_id == original.thread_id and after.runtime == "codex"


class _QuotaRuntime:
    def __init__(self, *, stop: str, reason: str) -> None:
        self.stop = stop
        self.reason = reason
        self.turns = []

    async def open(self, agent: object):
        from sevn.runtime.base import SessionRef

        return SessionRef(agent_id=agent.id)

    async def run_turn(self, turn: object):
        from sevn.runtime.events import RuntimeEvent

        self.turns.append(turn)
        if self.stop == "completed":
            yield RuntimeEvent(kind="text_delta", text=self.reason)
        yield RuntimeEvent(kind="turn_finished", stop=self.stop, reason=self.reason)

    async def close(self, _agent_id: str) -> None:
        pass


@asynccontextmanager
async def _failover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, backup: bool, stop: str):
    from sevn.runtime import worker

    load_modules("sevn.api.bots", "sevn.api.messages")
    first = _QuotaRuntime(stop="quota", reason="fixture quota")
    second = _QuotaRuntime(stop=stop, reason="fixture backup")
    monkeypatch.setattr(worker, "PydanticAIRuntime", lambda: first)
    monkeypatch.setattr(worker, "ClaudeRuntime", lambda **_kwargs: second)
    async with connected(tmp_path, monkeypatch) as (host, client):
        worker.bind(host.hub)
        frame, _ = await request(
            client, "bots.create", {"name": "Failover", "op_id": mint_id("op_")}
        )
        bot = ok(frame)
        if backup:
            frame, _ = await request(
                client,
                "bots.update",
                {
                    "bot_id": bot["id"],
                    "op_id": mint_id("op_"),
                    "backup_runtime": "claude",
                    "backup_model": "claude:sonnet",
                },
            )
            assert ok(frame)["backup_runtime"] == "claude"
        yield client, bot["id"], first, second


async def _send(tmp_path: Path, client: object, bot_id: str, *, agent_id: str | None = None) -> str:
    response, _ = await request(
        client,
        "messages.send",
        {"bot_id": bot_id, "text": "fixture", "op_id": mint_id("op_"), "agent_id": agent_id},
    )
    job = ok(response)
    rows = await poll_rows(
        tmp_path,
        "SELECT status FROM jobs WHERE id = ?",
        (job["job_id"],),
        lambda rows: bool(rows and rows[0]["status"] in {"done", "failed"}),
    )
    return rows[0]["status"]


async def test_quota_stop_fails_over_once_to_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async with _failover(tmp_path, monkeypatch, backup=True, stop="completed") as case:
        client, bot_id, main, backup = case
        assert await _send(tmp_path, client, bot_id) == "done"
        assert len(main.turns) == len(backup.turns) == 1
        assert main.turns[0].agent.id == backup.turns[0].agent.id
        assert main.turns[0].agent.thread_id == backup.turns[0].agent.thread_id
        rows = fetch_all(
            tmp_path,
            "SELECT failover_from, failover_reason FROM turns WHERE failover_from IS NOT NULL",
        )
        assert [tuple(row) for row in rows] == [("pydantic_ai", "fixture quota")]
        assert fetch_all(tmp_path, "SELECT 1 FROM events WHERE type = 'turn.failover'")


async def test_no_backup_no_failover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _failover(tmp_path, monkeypatch, backup=False, stop="completed") as case:
        client, bot_id, main, backup = case
        assert await _send(tmp_path, client, bot_id) == "failed"
        assert len(main.turns) == 1 and not backup.turns
        assert fetch_all(
            tmp_path, "SELECT 1 FROM events WHERE payload LIKE ?", ("%fixture quota%",)
        )


async def test_backup_quota_stop_fails_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async with _failover(tmp_path, monkeypatch, backup=True, stop="quota") as case:
        client, bot_id, main, backup = case
        assert await _send(tmp_path, client, bot_id) == "failed"
        assert len(main.turns) == len(backup.turns) == 1


async def test_main_runtime_returns_after_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.session import open_session
    from sqlalchemy import text

    async with _failover(tmp_path, monkeypatch, backup=True, stop="completed") as case:
        client, bot_id, main, backup = case
        assert await _send(tmp_path, client, bot_id) == "done"
        agent_id = main.turns[0].agent.id
        assert await _send(tmp_path, client, bot_id, agent_id=agent_id) == "done"
        assert len(main.turns) == 1 and len(backup.turns) == 2
        async with open_session() as session:
            await session.execute(
                text("UPDATE turns SET finished_at = '2020-01-01' WHERE failover_from IS NOT NULL")
            )
            await session.commit()
        assert await _send(tmp_path, client, bot_id, agent_id=agent_id) == "done"
        assert len(main.turns) == 2 and len(backup.turns) == 3


async def test_bots_update_rejects_unknown_backup_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    load_modules("sevn.api.bots")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Validate", "op_id": mint_id("op_")}
        )
        response, _ = await request(
            client,
            "bots.update",
            {
                "bot_id": ok(created)["id"],
                "backup_runtime": "uninstalled-fixture",
                "backup_model": "fixture",
                "op_id": mint_id("op_"),
            },
        )
        error = error_body(response)
        assert error["code"] == "invalid_params"
        assert "unknown" in str(error["data"]) and "backup_runtime" in str(error["data"])


@pytest.mark.live
async def test_live_codex_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.codex import CodexRuntime

    async with connected(tmp_path, monkeypatch) as (host, _):
        bot = await BotService().create("Codex live proof", runtime="codex", access="workspace")
        agent = await AgentService().spawn(bot.id)
        runtime = CodexRuntime(hub=host.hub)
        try:
            await runtime.open(agent)
            turn = TurnContext(agent=agent, bot=bot, text="Reply with the word ping.")
            async with asyncio.timeout(90):
                events = [event async for event in runtime.run_turn(turn)]
            assert any(
                event.kind == "text_delta" and "ping" in event.text.lower() for event in events
            )
            assert events[-1].kind == "turn_finished"
        finally:
            await runtime.close(agent.id)
