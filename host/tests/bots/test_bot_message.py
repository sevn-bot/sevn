"""Peer messaging routes receives, explicit replies, and bounded fan-out."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from support.chat import connected, fetch_all, insert_job, mint_id
from support.clock import ManualClock

pytestmark = pytest.mark.xfail(reason="green after W6", strict=False)


@asynccontextmanager
async def _peers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.tools.registry import TurnDeps

    monkeypatch.setenv("SEVN_DECISIONS__PROVIDER", "rules")
    async with connected(tmp_path, monkeypatch):
        bots = BotService()
        people = [await bots.create(name) for name in ("Sender", "Second", "Third")]
        lanes = [await AgentService().spawn(bot.id) for bot in people]
        contexts = [
            TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=mint_id("turn_"))
            for bot, agent in zip(people, lanes, strict=True)
        ]
        root = await insert_job(tmp_path, bot_id=people[0].id, agent_id=lanes[0].id, text="root")
        yield people, lanes, contexts, root


async def test_bot_message_routed_at_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_message

    async with _peers(tmp_path, monkeypatch) as (bots, lanes, contexts, root):
        job = await bot_message(
            contexts[0], to_bot_id=bots[1].id, text="Summarize", parent_job_id=root
        )
        row = fetch_all(
            tmp_path,
            "SELECT origin, to_bot_id, reply_to_agent_id, hop, agent_id FROM jobs WHERE id = ?",
            (job.id,),
        )[0]
        assert row["origin"] == "bot" and row["to_bot_id"] == bots[1].id
        assert row["reply_to_agent_id"] == lanes[0].id and row["hop"] == 1
        assert row["agent_id"] is not None and row["agent_id"] != lanes[0].id


async def test_reply_goes_to_asking_agent_by_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_message
    from sevn.tools.registry import TurnDeps

    async with _peers(tmp_path, monkeypatch) as (bots, lanes, contexts, root):
        ask = await bot_message(contexts[0], to_bot_id=bots[1].id, text="Check", parent_job_id=root)
        receiver = TurnDeps(bot_id=bots[1].id, agent_id=ask.agent_id, turn_id=mint_id("turn_"))
        await bot_message(receiver, to_bot_id=bots[0].id, text="Outcome: done", reply_to=ask.id)
        row = fetch_all(
            tmp_path,
            "SELECT agent_id FROM jobs WHERE to_bot_id = ? AND origin = 'bot'",
            (bots[0].id,),
        )[0]
        assert row["agent_id"] == lanes[0].id


async def test_hop_limit_8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sqlite3

    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_message

    async with _peers(tmp_path, monkeypatch) as (bots, _, contexts, root):
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute("UPDATE jobs SET hop = 8 WHERE id = ?", (root,))
        with pytest.raises(DomainError, match="hop") as caught:
            await bot_message(
                contexts[0], to_bot_id=bots[1].id, text="Overflow", parent_job_id=root
            )
        assert caught.value.code == "hop_limit"


@pytest.mark.parametrize("expire", [False, True], ids=["last_reply", "timeout_delivers_partial"])
async def test_fan_out_batches_replies_into_one_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expire: bool
):
    from sevn.tools.bots import bot_message, set_fanout_clock
    from sevn.tools.registry import TurnDeps

    async with _peers(tmp_path, monkeypatch) as (bots, lanes, contexts, root):
        clock = ManualClock()
        set_fanout_clock(clock)
        try:
            asks = [
                await bot_message(contexts[0], to_bot_id=bot.id, text="Check", parent_job_id=root)
                for bot in bots[1:]
            ]
            for name, ask in zip(("second", "third"), asks, strict=True):
                sender = TurnDeps(
                    bot_id=ask.to_bot_id, agent_id=ask.agent_id, turn_id=mint_id("turn_")
                )
                await bot_message(
                    sender, to_bot_id=bots[0].id, text=f"Outcome: {name}", reply_to=ask.id
                )
                if name == "second":
                    assert not fetch_all(
                        tmp_path,
                        "SELECT id FROM jobs WHERE to_bot_id = ? AND origin = 'bot'",
                        (bots[0].id,),
                    )
                    if expire:
                        clock.advance(1800)
                        break
            from support.chat import poll_rows

            rows = await poll_rows(
                tmp_path,
                "SELECT agent_id, text FROM jobs WHERE to_bot_id = ? AND origin = 'bot'",
                (bots[0].id,),
                bool,
            )
            assert len(rows) == 1 and rows[0]["agent_id"] == lanes[0].id
            assert "Outcome: second" in rows[0]["text"]
            assert ("Outcome: third" in rows[0]["text"]) is not expire
        finally:
            set_fanout_clock(None)


async def test_no_reply_when_expects_reply_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_message

    async with _peers(tmp_path, monkeypatch) as (bots, _, contexts, root):
        job = await bot_message(
            contexts[0],
            to_bot_id=bots[1].id,
            text="FYI",
            expects_reply=False,
            parent_job_id=root,
        )
        row = fetch_all(
            tmp_path, "SELECT expects_reply, reply_to_agent_id FROM jobs WHERE id = ?", (job.id,)
        )[0]
        assert row["expects_reply"] == 0 and row["reply_to_agent_id"] is None


async def test_task_not_sent_back_to_sender(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_message

    async with _peers(tmp_path, monkeypatch) as (bots, _, contexts, root):
        with pytest.raises(DomainError, match="sender") as caught:
            await bot_message(contexts[0], to_bot_id=bots[0].id, text="Loop", parent_job_id=root)
        assert caught.value.code == "sender_loop"


async def test_successful_peer_tool_ends_native_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fakes.models import function_model
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime
    from support.canary import model_request_payloads
    from support.chat import insert_turn

    async with _peers(tmp_path, monkeypatch) as (bots, lanes, _, root):
        turn_id = await insert_turn(
            tmp_path,
            agent_id=lanes[0].id,
            thread_id=lanes[0].thread_id,
            job_id=root,
            status="running",
        )
        model = function_model(
            [
                [
                    {
                        "kind": "tool",
                        "name": "bot.message",
                        "args": {"to_bot_id": bots[1].id, "text": "Summarize"},
                    }
                ],
                [{"kind": "text", "text": "Unexpected extra model round"}],
            ],
            model_name="w6-peer-exit",
        )
        runtime = PydanticAIRuntime(model=model)
        context = TurnContext(
            agent=lanes[0], bot=bots[0], text="Delegate the work", turn_id=turn_id, job_id=root
        )
        events = [event async for event in runtime.run_turn(context)]
        assert events[-1].kind == "turn_finished"
        assert events[-1].text == "Peer message queued."
        assert (
            len([item for item in model_request_payloads() if item["model_name"] == "w6-peer-exit"])
            == 1
        )
        assert fetch_all(
            tmp_path,
            "SELECT id FROM jobs WHERE to_bot_id = ? AND origin = 'bot'",
            (bots[1].id,),
        )


async def test_reply_cannot_reuse_a_lower_hop_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    from sevn.domain.agents import AgentService
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_message
    from sevn.tools.registry import TurnDeps
    from support.chat import insert_turn

    async with _peers(tmp_path, monkeypatch) as (bots, _, contexts, root):
        earlier = await bot_message(
            contexts[0], to_bot_id=bots[1].id, text="Older task", parent_job_id=root
        )
        agent = await AgentService().get(earlier.agent_id)
        active = await insert_job(
            tmp_path, bot_id=bots[1].id, agent_id=agent.id, text="Current deeply nested task"
        )
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute("UPDATE jobs SET hop = 8 WHERE id = ?", (active,))
        turn = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=active, status="running"
        )
        deps = TurnDeps(bot_id=bots[1].id, agent_id=agent.id, turn_id=turn)
        with pytest.raises(DomainError, match="hop") as caught:
            await bot_message(
                deps, to_bot_id=bots[0].id, text="Outcome: bypass", reply_to=earlier.id
            )
        assert caught.value.code == "hop_limit"
