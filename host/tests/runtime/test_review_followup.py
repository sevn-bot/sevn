"""Regressions from the fourth PR9 review, through real host/runtime paths."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.memory.store import MemoryStore
from sevn.runtime.models import use_model
from sevn.runtime.worker import bind
from support.botcore import arm_configured, upgrade_home
from support.chat import connected, fetch_all, load_modules, mint_id, ok, poll_rows, request


async def test_cancel_with_two_backlogs_respects_bot_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_configured(monkeypatch, tmp_path)
    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "1")
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    release = asyncio.Event()
    started: asyncio.Queue[None] = asyncio.Queue()

    async def respond(_messages, _info):
        started.put_nowait(None)
        await release.wait()
        return ModelResponse(parts=[TextPart("ok")])

    use_model(FunctionModel(respond))
    load_modules("sevn.api.bots", "sevn.api.messages")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            worker = bind(host.hub)

            async def send(text, agent_id=None):
                params = {"bot_id": bot.id, "text": text, "op_id": mint_id("op_")}
                if agent_id:
                    params["agent_id"] = agent_id
                return ok((await request(client, "messages.send", params))[0])

            first = await send("first request")
            await asyncio.wait_for(started.get(), 5)
            turns = fetch_all(tmp_path, "SELECT id FROM turns WHERE status='running'")
            await send("follow-up", first["agent_id"])
            await send("/new second lane")
            ok(
                (
                    await request(
                        client, "turns.cancel", {"turn_id": turns[0]["id"], "op_id": mint_id("op_")}
                    )
                )[0]
            )
            await asyncio.wait_for(started.get(), 5)
            await worker.settle(first["agent_id"])
            await asyncio.sleep(0.1)
            assert len(fetch_all(tmp_path, "SELECT id FROM turns WHERE status='running'")) == 1
            assert started.empty()
            release.set()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs",
                (),
                lambda rows: all(row["status"] in {"done", "cancelled"} for row in rows),
            )
    finally:
        release.set()
        use_model(None)


@pytest.mark.parametrize("restart", [False, True])
async def test_memory_deletion_survives_failed_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    from sevn.memory import context

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    store = MemoryStore()
    turn_id = mint_id("turn_")
    memory = await store.save(bot.id, "fixture preference", turn_id=turn_id, tier="pinned")
    await store.commit(turn_id)
    captured = []

    async def respond(messages, _info):
        captured.append(str(messages))
        if len(captured) == 2:
            raise RuntimeError("simulated provider failure")
        return ModelResponse(parts=[TextPart("ok")])

    use_model(FunctionModel(respond))
    load_modules("sevn.api.bots", "sevn.api.messages")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)

            async def send(text, agent_id=None, expected="done"):
                params = {"bot_id": bot.id, "text": text, "op_id": mint_id("op_")}
                if agent_id:
                    params["agent_id"] = agent_id
                sent = ok((await request(client, "messages.send", params))[0])
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id=?",
                    (sent["job_id"],),
                    lambda rows: bool(rows) and rows[0]["status"] == expected,
                )
                return sent

            first = await send("first request")
            await store.delete(memory.id)
            await send("fails", first["agent_id"], "failed")
            if restart:
                context._shown.clear()
            await send("retry", first["agent_id"])
    finally:
        use_model(None)
    assert len(captured) == 3
    assert "removed, no longer holds: fixture preference" in captured[2]


async def test_staged_promotions_reserve_pinned_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    store = MemoryStore()
    seed = mint_id("turn_")
    first = await store.save(bot.id, "a" * 3000, turn_id=seed)
    second = await store.save(bot.id, "b" * 3000, turn_id=seed)
    await store.commit(seed)
    turn_id = mint_id("turn_")
    await store.stage_tier(first.id, "pinned", actor="bot", revision=1, turn_id=turn_id)
    with pytest.raises(DomainError, match="pinned memory budget exceeded") as caught:
        await store.stage_tier(second.id, "pinned", actor="bot", revision=1, turn_id=turn_id)
    assert caught.value.code == "pinned_budget"
    await store.rollback(turn_id)


async def test_missing_route_target_continues_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.decisions.base import RouteDecision, attempt_for
    from sevn.decisions.llm import LLMDecider
    from sevn.decisions.registry import decide
    from sevn.domain.routing import RoutedMessage, RouterContext
    from sevn.store.db import utcnow

    arm_configured(monkeypatch, tmp_path)
    monkeypatch.setenv("SEVN_DECISIONS__PROVIDER", "llm")
    monkeypatch.setenv("SEVN_OLLAMA_URL", "")
    await upgrade_home(tmp_path)

    async def invalid(_self, _state):
        return attempt_for(RouteDecision("follow_up", "missing", 1.0, "llm"))

    monkeypatch.setattr(LLMDecider, "attempt", invalid)
    context = RouterContext(
        bot_id="bot_fixture",
        open_agents=[],
        pending_questions=[],
        recent_user_messages={},
        runtime="pydantic_ai",
    )
    message = RoutedMessage(
        text="hello",
        author="user",
        created_at=utcnow(),
        source="user",
        new_agent=False,
        reply_to=None,
        reply_to_agent_id=None,
        agent_id=None,
    )
    chosen = await decide(message, context, record=False)
    assert chosen.path == "default"
    assert chosen.intent == "new_request"


def test_routing_choices_keep_ids_and_separator_titles() -> None:
    from sevn.decisions.default import DefaultDecider
    from sevn.domain.routing import OpenAgent, RouterContext, _message_parts

    context = RouterContext(
        bot_id="bot_fixture",
        open_agents=[
            OpenAgent(id=key, title="A|B", summary="", status="idle")
            for key in ("agent_first", "agent_second")
        ],
        pending_questions=[],
        recent_user_messages={},
        runtime="pydantic_ai",
    )
    parts = _message_parts("hello", DefaultDecider().decide(context), "")
    choices = json.loads(parts[1]["choices"])
    assert choices == [
        {"label": "New task", "agent_id": None},
        {"label": "Continue: A|B", "agent_id": "agent_first"},
        {"label": "Continue: A|B", "agent_id": "agent_second"},
    ]


@pytest.mark.parametrize("approval_before", [False, True])
async def test_answer_that_beats_the_waiting_write_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approval_before: bool
) -> None:
    """The question is answered after the turn saw it open, before the turn is stored."""
    from fakes.models import function_model
    from sevn.domain import routing
    from sevn.runtime.turn import TurnRunner

    about_to_store, answered, stored = asyncio.Event(), asyncio.Event(), asyncio.Event()
    persist_waiting = TurnRunner._persist_waiting
    resume_answered = routing._resume_answered

    async def late_persist(self: TurnRunner, *args: Any, **kwargs: Any) -> Any:
        if args[5].approvals:
            return await persist_waiting(self, *args, **kwargs)
        about_to_store.set()
        await answered.wait()
        try:
            return await persist_waiting(self, *args, **kwargs)
        finally:
            stored.set()

    async def resume_after_store(agent_id: str, turn_ids: set[str]) -> None:
        answered.set()
        await stored.wait()
        await resume_answered(agent_id, turn_ids)

    monkeypatch.setattr(TurnRunner, "_persist_waiting", late_persist)
    monkeypatch.setattr(routing, "_resume_answered", resume_after_store)
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof", access="full")
    question = {"kind": "tool", "name": "user.ask", "args": {"question": "Which day?"}}
    approval_call = {"kind": "tool", "name": "shell", "args": {"command": "echo hi"}}
    stages = [[question], [{"kind": "text", "text": "ok"}]]
    if approval_before:
        stages.insert(0, [approval_call])
    use_model(function_model(stages))
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            first = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot.id, "text": "book it", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            if approval_before:
                rows = await poll_rows(
                    tmp_path,
                    "SELECT id FROM pending_requests WHERE kind='approval' AND status='waiting'",
                    (),
                    bool,
                )
                params = {"pending_id": rows[0]["id"], "answer": "deny", "op_id": mint_id("op_")}
                ok((await request(client, "pending.answer", params))[0])
            await asyncio.wait_for(about_to_store.wait(), 10)
            answer = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot.id, "text": "Tuesday", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            assert answer["agent_id"] == first["agent_id"]
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (answer["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            turns = fetch_all(tmp_path, "SELECT status FROM turns ORDER BY started_at", ())
            assert [row["status"] for row in turns] == ["done", "done"]
            agents = fetch_all(
                tmp_path, "SELECT status FROM agents WHERE id=?", (answer["agent_id"],)
            )
            assert agents[0]["status"] == "idle"
    finally:
        answered.set()
        use_model(None)


@pytest.mark.parametrize(
    "stop",
    [
        "cancel",
        "cancel_still_open",
        "cancel_still_open_in_fallback",
        "cancel_in_fallback",
        "shutdown",
    ],
)
async def test_stop_while_an_answered_question_is_saved_keeps_a_whole_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """A stop lands while a turn whose question was just answered is being stored.

    The answer closed the turn and committed its memory, so the turn stays done
    and gets its reply. An earlier approval keeps the turn open past the answer
    (``cancel_still_open``); a cancel then applies and drops the staged memory.
    """
    from fakes.models import function_model
    from sevn.runtime import turn as turns
    from sevn.runtime import worker as workers
    from sevn.runtime.turn import TurnRunner

    still_open = stop.startswith("cancel_still_open")
    in_fallback_stop = stop.endswith("in_fallback")
    about_to_store, release = asyncio.Event(), asyncio.Event()
    in_fallback, finish_fallback = asyncio.Event(), asyncio.Event()
    persist_waiting, finish_job = TurnRunner._persist_waiting, turns.finish_job

    async def late_persist(self: TurnRunner, *args: Any, **kwargs: Any) -> Any:
        if args[5].approvals:
            return await persist_waiting(self, *args, **kwargs)
        about_to_store.set()
        await release.wait()
        return await persist_waiting(self, *args, **kwargs)

    async def late_finish(session: Any, job_id: str, status: str, when: Any) -> None:
        # The fallback has written the memory by now, but has not committed.
        if status == "done":
            in_fallback.set()
            if in_fallback_stop:
                await finish_fallback.wait()
        await finish_job(session, job_id, status, when)

    monkeypatch.setattr(TurnRunner, "_persist_waiting", late_persist)
    monkeypatch.setattr(turns, "finish_job", late_finish)
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof", access="full")
    question = {"kind": "tool", "name": "user.ask", "args": {"question": "Which day?"}}
    save = {"kind": "tool", "name": "memory.save", "args": {"text": "books on Tuesdays"}}
    stages = [[save, question], [{"kind": "text", "text": "ok"}]]
    if still_open:
        stages.insert(0, [{"kind": "tool", "name": "shell", "args": {"command": "echo hi"}}])
    use_model(function_model(stages))
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            send = {"bot_id": bot.id, "text": "book it", "op_id": mint_id("op_")}
            first = ok((await request(client, "messages.send", send))[0])
            if still_open:
                rows = await poll_rows(
                    tmp_path,
                    "SELECT id FROM pending_requests WHERE kind='approval' AND status='waiting'",
                    (),
                    bool,
                )
                params = {"pending_id": rows[0]["id"], "answer": "deny", "op_id": mint_id("op_")}
                ok((await request(client, "pending.answer", params))[0])
            await asyncio.wait_for(about_to_store.wait(), 10)
            worker = workers.current()
            assert worker is not None
            (turn,) = fetch_all(tmp_path, "SELECT id FROM turns", ())
            task = worker._board.task(turn["id"])
            assert task is not None

            # The cancel reads the turn as still open, then the answer closes it.
            read, go, interrupted = asyncio.Event(), asyncio.Event(), asyncio.Event()
            choose = worker._choose

            async def late_choose(agent_id: str) -> Any:
                runtime = await choose(agent_id)
                if asyncio.current_task() is stopping:
                    interrupt = runtime.interrupt

                    async def watched(live: str) -> None:
                        # The worker cancels the task in the same step as this returns.
                        await interrupt(live)
                        interrupted.set()

                    monkeypatch.setattr(runtime, "interrupt", watched)
                    read.set()
                    await go.wait()
                return runtime

            monkeypatch.setattr(worker, "_choose", late_choose)
            stopping: asyncio.Task[Any] | None = None
            if stop in ("cancel", "cancel_still_open", "cancel_in_fallback"):
                stopping = asyncio.create_task(worker.cancel(turn["id"]))
                await asyncio.wait_for(read.wait(), 10)
            send = {"bot_id": bot.id, "text": "Tuesday", "op_id": mint_id("op_")}
            answer = ok((await request(client, "messages.send", send))[0])
            assert answer["agent_id"] == first["agent_id"]
            (row,) = fetch_all(tmp_path, "SELECT status FROM turns WHERE id=?", (turn["id"],))
            assert (row["status"] == "done") is (not still_open)

            if in_fallback_stop:
                release.set()
                await asyncio.wait_for(in_fallback.wait(), 10)
            go.set()
            if stop == "cancel_still_open_in_fallback":
                stopping = asyncio.create_task(worker.cancel(turn["id"]))
            if stopping is None:
                stopping = asyncio.create_task(worker.aclose())
                await asyncio.sleep(0)
            else:
                await asyncio.wait_for(interrupted.wait(), 10)
            assert task.cancelling()
            release.set()
            finish_fallback.set()
            await asyncio.wait_for(stopping, 10)

            (row,) = fetch_all(
                tmp_path, "SELECT status, model_messages FROM turns WHERE id=?", (turn["id"],)
            )
            replies = fetch_all(
                tmp_path,
                "SELECT id FROM messages WHERE turn_id=? AND role='assistant'",
                (turn["id"],),
            )
            memories = fetch_all(tmp_path, "SELECT id FROM memories", ())
            if still_open:
                assert row["status"] == "cancelled"
                assert memories == []
            else:
                assert len(memories) == 1
                assert row["status"] == "done"
                assert row["model_messages"] not in (None, "null")
                assert len(replies) == 1
            if stop != "shutdown":
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id=?",
                    (answer["job_id"],),
                    lambda rows: bool(rows) and rows[0]["status"] == "done",
                )
    finally:
        release.set()
        finish_fallback.set()
        use_model(None)


@pytest.mark.parametrize("approval_first,sequential", [(False, False), (True, False), (True, True)])
async def test_question_and_approval_complete_in_either_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approval_first: bool, sequential: bool
) -> None:
    from fakes.models import function_model

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof", access="full")
    question = {"kind": "tool", "name": "user.ask", "args": {"question": "Which day?"}}
    approval_call = {"kind": "tool", "name": "shell", "args": {"command": "echo hi"}}
    stages = [[approval_call], [question]] if sequential else [[question, approval_call]]
    stages.append([{"kind": "text", "text": "ok"}])
    use_model(function_model(stages))
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            await request(
                client,
                "messages.send",
                {"bot_id": bot.id, "text": "book it", "op_id": mint_id("op_")},
            )
            rows = await poll_rows(
                tmp_path,
                "SELECT id,turn_id,kind FROM pending_requests WHERE status='waiting'",
                (),
                lambda rows: len(rows) == (1 if sequential else 2),
            )
            approval = next(row for row in rows if row["kind"] == "approval")

            async def answer_approval():
                ok(
                    (
                        await request(
                            client,
                            "pending.answer",
                            {
                                "pending_id": approval["id"],
                                "answer": "deny",
                                "op_id": mint_id("op_"),
                            },
                        )
                    )[0]
                )

            if approval_first:
                await answer_approval()
            if sequential:
                await poll_rows(
                    tmp_path,
                    "SELECT id FROM pending_requests WHERE kind='question' AND status='waiting'",
                    (),
                    bool,
                )
            answer = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot.id, "text": "Tuesday", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            if not approval_first:
                original = fetch_all(
                    tmp_path, "SELECT status FROM turns WHERE id=?", (approval["turn_id"],)
                )
                assert original[0]["status"] == "waiting"
                await answer_approval()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (answer["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            assert (
                fetch_all(tmp_path, "SELECT id FROM pending_requests WHERE status='waiting'") == []
            )
            assert (
                fetch_all(tmp_path, "SELECT status FROM turns WHERE id=?", (approval["turn_id"],))[
                    0
                ]["status"]
                == "done"
            )
    finally:
        use_model(None)


async def test_uncorrelated_correction_does_not_change_another_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.decisions.base import RouteDecision, attempt_for
    from sevn.decisions.log import mark_corrected, record_attempt

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    await record_attempt("fixture", attempt_for(RouteDecision("new_request", None, 1.0, "rule")))
    await mark_corrected(None, "agent_other")
    assert fetch_all(tmp_path, "SELECT corrected_to FROM decision_log")[0]["corrected_to"] is None


async def test_capacity_rejection_retries_a_kick_received_during_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.models import function_model

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    use_model(function_model([{"kind": "text", "text": "completed"}]))
    load_modules("sevn.api.bots", "sevn.api.messages")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            worker = bind(host.hub)
            reserve = worker._reserve
            rejected = False

            async def slot_freed_before_return(agent_id: str) -> bool:
                nonlocal rejected
                if not rejected:
                    rejected = True
                    # Another lane finishes after this pump observes the cap,
                    # but before its pending session teardown completes.
                    worker.kick(agent_id)
                    await asyncio.sleep(0)
                    return False
                return await reserve(agent_id)

            monkeypatch.setattr(worker, "_reserve", slot_freed_before_return)
            sent = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {
                            "bot_id": bot.id,
                            "text": "one job",
                            "op_id": mint_id("op_"),
                        },
                    )
                )[0]
            )
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (sent["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            assert rejected
    finally:
        use_model(None)


async def test_user_pin_credits_an_existing_staged_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    store = MemoryStore()
    row = await store.save(bot.id, "x" * 3000, tier="recall", origin="bot", turn_id="turn_seed")
    await store.commit("turn_seed")
    await store.stage_tier(row.id, "pinned", actor="bot", revision=row.revision, turn_id="turn_pin")
    pinned = await store.pin(row.id, tier="pinned", revision=row.revision)
    assert pinned.tier == "pinned"
    # The concurrent user mutation still invalidates the stale turn revision.
    with pytest.raises(DomainError, match="revision conflict") as caught:
        await store.commit("turn_pin")
    assert caught.value.code == "revision_conflict"
    assert (await store.list_for(bot.id))[0].tier == "pinned"


async def test_free_slot_starts_idle_lane_while_busy_lane_has_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_configured(monkeypatch, tmp_path)
    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "2")
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    releases = [asyncio.Event() for _ in range(4)]
    started = asyncio.Queue()
    calls = 0

    async def respond(messages, _info):
        nonlocal calls
        index = calls
        calls += 1
        started.put_nowait(str(messages))
        await releases[index].wait()
        return ModelResponse(parts=[TextPart("ok")])

    use_model(FunctionModel(respond))
    load_modules("sevn.api.bots", "sevn.api.messages")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)

            async def send(text, agent_id=None):
                params = {"bot_id": bot.id, "text": text, "op_id": mint_id("op_")}
                if agent_id:
                    params["agent_id"] = agent_id
                return ok((await request(client, "messages.send", params))[0])

            first = await send("first lane")
            await asyncio.wait_for(started.get(), 5)
            await send("/new second lane")
            await asyncio.wait_for(started.get(), 5)
            await send("queued followup", first["agent_id"])
            third = await send("/new third lane")
            releases[1].set()
            next_prompt = await asyncio.wait_for(started.get(), 5)
            assert "third lane" in next_prompt
            running = fetch_all(
                tmp_path, "SELECT status FROM agents WHERE id = ?", (third["agent_id"],)
            )
            assert running[0]["status"] == "running"
            assert not releases[0].is_set()
    finally:
        for release in releases:
            release.set()
        use_model(None)


async def test_answered_question_releases_shared_path_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.models import function_model
    from sevn.domain.agents import AgentService
    from sevn.domain.routing import _resolve_answer
    from sevn.domain.workspace import acquire_write

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    bot = await BotService().create("Proof")
    use_model(
        function_model(
            [
                [{"kind": "tool", "name": "user.ask", "args": {"question": "When?"}}],
                [{"kind": "text", "text": "Waiting for your answer"}],
            ]
        )
    )
    load_modules("sevn.api.bots", "sevn.api.messages")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            sent = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot.id, "text": "schedule this", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            await poll_rows(
                tmp_path,
                "SELECT model_messages FROM turns WHERE agent_id = ? AND status = 'waiting'",
                (sent["agent_id"],),
                lambda rows: bool(rows) and rows[0]["model_messages"] is not None,
            )
            path = str(Path(bot.workspace_path) / "shared" / "fixture.txt")
            await acquire_write(sent["agent_id"], path)
            sibling = await AgentService().spawn(bot.id)
            with pytest.raises(DomainError) as caught:
                await acquire_write(sibling.id, path)
            assert caught.value.code == "path_locked"
            await _resolve_answer(sent["agent_id"], "Tomorrow")
            await acquire_write(sibling.id, path)
            locks = fetch_all(tmp_path, "SELECT agent_id FROM agent_locks WHERE path = ?", (path,))
            assert locks[0]["agent_id"] == sibling.id
    finally:
        use_model(None)
