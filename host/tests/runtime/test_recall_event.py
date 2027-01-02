"""Each turn that builds a prompt records which memories it added, never their text."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fakes.models import function_model
from support.canary import canary, model_request_payloads, reset_model_requests
from support.chat import (
    connected,
    db_path,
    drain,
    fetch_all,
    load_modules,
    mint_id,
    ok,
    poll_rows,
    request,
)
from support.memory import handshake
from support.retrieval import seed_memory

_FIELDS = {
    "bot_id",
    "agent_id",
    "turn_id",
    "source",
    "mode",
    "injected",
    "skipped",
    "candidates",
    "budget_bytes",
    "used_bytes",
}


def _arm(host: Any, script: Any = None) -> None:
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    reset_model_requests()
    use_model(function_model(script or [{"kind": "text", "text": "done"}]))
    bind(host.hub)


async def _bot(client: Any, home: Path) -> str:
    """A bot whose recall tier is over the size rule."""
    frame, _ = await request(
        client, "bots.create", {"name": "Nimbus", "access": "full", "op_id": mint_id("op_")}
    )
    bot_id = str(ok(frame)["id"])
    for index in range(60):
        seed_memory(home, bot_id, f"filler{index} " + "z" * 95, minute=index)
    return bot_id


async def _send(client: Any, bot_id: str, text: str, agent_id: str | None = None) -> dict[str, Any]:
    params = {"bot_id": bot_id, "text": text, "op_id": mint_id("op_")}
    if agent_id is not None:
        params["agent_id"] = agent_id
    return ok((await request(client, "messages.send", params))[0])


async def _done(home: Path, job: dict[str, Any]) -> None:
    await poll_rows(
        home,
        "SELECT status FROM jobs WHERE id = ?",
        (str(job["job_id"]),),
        lambda rows: bool(rows) and rows[0]["status"] == "done",
    )


def _events(home: Path) -> list[dict[str, Any]]:
    rows = fetch_all(home, "SELECT payload FROM events WHERE type = 'turn.recall' ORDER BY seq")
    return [json.loads(row["payload"]) for row in rows]


async def test_turn_emits_one_recall_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(host)
        bot_id = await _bot(client, tmp_path)
        orchid = seed_memory(tmp_path, bot_id, "water the orchid on Mondays", minute=99)
        job = await _send(client, bot_id, "when do I water the orchid")
        await _done(tmp_path, job)
        events = _events(tmp_path)
        assert len(events) == 1
        event = events[0]
        turn = fetch_all(tmp_path, "SELECT id FROM turns")[0]["id"]
        assert set(event) == _FIELDS
        assert event == {
            "bot_id": bot_id,
            "agent_id": job["agent_id"],
            "turn_id": turn,
            "source": "memory",
            "mode": "query",
            "injected": [orchid],
            "skipped": [],
            "candidates": 1,
            "budget_bytes": 1024,
            "used_bytes": len("water the orchid on Mondays"),
        }
        assert "water the orchid on Mondays" in str(model_request_payloads()[0]["messages"])
        # The next turn of the lane adds nothing, and says so.
        await _done(tmp_path, await _send(client, bot_id, "thanks", str(job["agent_id"])))
        assert [item["mode"] for item in _events(tmp_path)] == ["query", "none"]


async def test_event_holds_ids_not_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(host)
        bot_id = await _bot(client, tmp_path)
        with canary() as probe:
            second, _session = host.open()
            await handshake(second, host.token)
            probe.watch(second)
            body = f"the orchid shop code is {probe.value}"
            saved = seed_memory(tmp_path, bot_id, body, minute=99)
            job = await _send(client, bot_id, f"is {probe.value} the orchid shop code")
            await _done(tmp_path, job)
            assert _events(tmp_path)[0]["injected"] == [saved]
            probe.assert_absent(probe.value)
            # Ordinary words of the memory and the query stay out of the event as well.
            assert "orchid" not in json.dumps(_events(tmp_path))
            probe.assert_absent_from("the orchid shop code is", "events", "op_log", "logs")
            frames = [frame for frame in probe._frames if "turn.recall" in frame]
            assert frames and all(saved in frame for frame in frames)
            assert "orchid" not in str(frames)


async def test_resumed_approval_emits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(
            host,
            [
                [{"kind": "tool", "name": "shell", "args": {"command": "echo hi"}}],
                [{"kind": "text", "text": "done"}],
            ],
        )
        bot_id = await _bot(client, tmp_path)
        job = await _send(client, bot_id, "run it")
        waiting = await poll_rows(
            tmp_path,
            "SELECT id FROM pending_requests WHERE status = 'waiting'",
            (),
            lambda rows: bool(rows),
        )
        assert len(_events(tmp_path)) == 1
        answer = {"pending_id": waiting[0]["id"], "answer": "approve", "op_id": mint_id("op_")}
        ok((await request(client, "pending.answer", answer))[0])
        await _done(tmp_path, job)
        assert len(_events(tmp_path)) == 1


async def test_mode_all_emits_mode_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    monkeypatch.setenv("SEVN_MEMORY__RECALL_MODE", "all")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(host)
        bot_id = await _bot(client, tmp_path)
        pinned = seed_memory(tmp_path, bot_id, "answer in French", tier="pinned")
        await _done(tmp_path, await _send(client, bot_id, "hello"))
        (event,) = _events(tmp_path)
        assert (event["mode"], len(event["injected"])) == ("all", 60)
        assert pinned not in event["injected"]
        assert "filler59" in str(model_request_payloads()[0]["messages"])


async def test_event_is_durable_and_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.events import EVENTS
    from sevn.contracts.panel import RecallUsage

    assert EVENTS["turn.recall"].durable
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(host)
        bot_id = await _bot(client, tmp_path)
        await _done(tmp_path, await _send(client, bot_id, "hello there"))
        second, _session = host.open()
        await handshake(second, host.token)
        res, earlier = await request(second, "sync.since", {"seq": 0, "limit": 200})
        ok(res)
        frames = [*earlier, *await drain(second)]
        (replayed,) = [frame for frame in frames if frame.get("k") == "turn.recall"]
        assert replayed["d"] == _events(tmp_path)[0]
        assert RecallUsage.model_validate(replayed["d"]).source == "memory"


def _request_handoff(home: Path) -> None:
    with sqlite3.connect(db_path(home)) as connection:
        connection.execute("UPDATE agents SET runtime_transfer_pending = 1")


async def test_a_handoff_is_searched_with_the_request_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packet in front of the request would use up the words a search reads."""
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        _arm(host)
        bot_id = await _bot(client, tmp_path)
        orchid = seed_memory(tmp_path, bot_id, "water the orchid on Mondays", minute=99)
        # The packet repeats the lane's history: more words than a search reads.
        job = await _send(client, bot_id, " ".join(f"chatter{n}" for n in range(30)))
        await _done(tmp_path, job)
        # Off the event loop: the host may still be writing, and must be able to finish.
        await asyncio.to_thread(_request_handoff, tmp_path)
        text = "when do I water the orchid"
        await _done(tmp_path, await _send(client, bot_id, text, str(job["agent_id"])))
        prompt = str(model_request_payloads()[-1]["messages"])
        assert "Runtime handoff" in prompt
        assert "chatter0" in prompt
        assert prompt.count(text) == 1
        assert _events(tmp_path)[-1]["injected"] == [orchid]


async def test_handoff_excludes_pending_and_later_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.domain.session import open_session
    from sevn.runtime.transfer import transfer_for
    from sevn.store.models import Message, Turn

    async with connected(tmp_path, monkeypatch):
        bot = await BotService().create("Handoff")
        agent = await AgentService().spawn(bot.id)
        start = datetime.now(UTC)
        earlier = start - timedelta(seconds=1)
        later = start + timedelta(seconds=1)
        current = ""
        async with open_session() as session:
            for label, status, began, ended in (
                ("previous", "done", earlier, earlier),
                ("current", "running", start, None),
                ("pending", "queued", earlier, None),
                ("following", "queued", later, None),
                ("paused", "waiting", earlier, None),
                ("failed", "failed", earlier, earlier),
                ("hidden", "done", earlier, earlier),
                ("overlap", "done", earlier, later),
                ("future", "done", later, later),
            ):
                turn = Turn(
                    id=mint_id("turn_"),
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_ids=[],
                    status=status,
                    model=bot.model,
                    usage={},
                    model_messages=[
                        {"parts": [{"part_kind": "tool-call", "tool_name": f"tool-{label}"}]}
                    ],
                    started_at=began,
                    finished_at=ended,
                )
                if label == "current":
                    current = turn.id
                session.add(
                    Message(
                        id=mint_id("msg_"),
                        agent_id=agent.id,
                        thread_id=agent.thread_id,
                        turn=turn,
                        role="user",
                        author="user",
                        parts=[{"type": "text", "text": f"request-{label}"}],
                        created_at=began,
                        hidden=label == "hidden",
                    )
                )
            await session.commit()

        packet = await transfer_for(agent, bot, current)
        # A failed turn is over too, so its request stays part of the conversation.
        assert set(re.findall(r"user: request-(\w+)", packet)) == {"previous", "failed"}
        assert set(re.findall(r"tool-(\w+)", packet)) == {"previous", "failed", "hidden"}
