"""Router actions, parallel agents, lifecycle, and reroute."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_jev import FakeJev
from fakes.models import TurnGate, function_model
from support.canary import reset_model_requests
from support.chat import (
    connected,
    fetch_all,
    load_modules,
    mint_id,
    ok,
    poll_rows,
    request,
)


async def _create_bot(client: object, **extra: object) -> dict[str, object]:
    frame, _earlier = await request(
        client,
        "bots.create",
        {"name": "Nimbus", "op_id": mint_id("op_"), **extra},
    )
    return ok(frame)


async def _send(client: object, bot_id: object, text: str, **extra: object) -> dict[str, object]:
    frame, _earlier = await request(
        client,
        "messages.send",
        {"bot_id": bot_id, "text": text, "op_id": mint_id("op_"), **extra},
    )
    return ok(frame)


def _parse_time(value: object) -> datetime:
    assert isinstance(value, str)
    return datetime.fromisoformat(value)


def _install(
    script: list[dict[str, object]],
    *,
    gate: TurnGate | None = None,
    pause: asyncio.Event | None = None,
    recorded: asyncio.Event | None = None,
) -> None:
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model

    use_client(FakeJev(script=script))
    use_model(
        function_model(
            [{"kind": "text", "text": "ok"}],
            gate=gate,
            pause=pause,
            recorded=recorded,
        )
    )


def _clear() -> None:
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model

    use_client(None)
    use_model(None)


async def _quiet_worker() -> None:
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None:
        await worker.aclose()


def _events(home: Path, kind: str) -> list[dict[str, object]]:
    rows = fetch_all(home, "SELECT type, payload FROM events WHERE type = ?", (kind,))
    return [dict(row) for row in rows]


async def test_new_request_spawns_agent_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.worker import bind

    reset_model_requests()
    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [
            {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)},
            {"message.intent": ("new_request", 0.96), "message.target_agent": ("none", 0.9)},
        ],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "plan a trip to Lisbon")
            await gate.until(lambda: gate.active >= 1)
            second = await _send(client, bot["id"], "fix the invoice script")
            await gate.until(lambda: gate.active >= 2)
            assert second["agent_id"] != first["agent_id"]
            assert gate.max_active >= 2
            jobs = fetch_all(
                tmp_path,
                "SELECT agent_id, started_at, finished_at FROM jobs ORDER BY created_at",
            )
            assert len(jobs) == 2
            assert jobs[0]["started_at"] is not None
            assert jobs[1]["started_at"] is not None
            assert _parse_time(jobs[1]["started_at"]) < (
                _parse_time(jobs[0]["finished_at"])
                if jobs[0]["finished_at"] is not None
                else datetime.max.replace(tzinfo=UTC)
            )
    finally:
        gate.release_all.set()
        _clear()


async def test_follow_up_queues_on_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.runtime.worker import bind

    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [
            {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)},
            {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)},
        ],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "plan a trip")
            await gate.until(lambda: gate.active == 1)
            second = await _send(client, bot["id"], "fix the invoice", new_agent=True)
            await gate.until(lambda: gate.active == 2)
            gate.release_all.set()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs",
                (),
                lambda rows: len(rows) == 2 and all(row["status"] == "done" for row in rows),
            )
            _clear()
            _install(
                [
                    {
                        "message.intent": ("follow_up", 0.95),
                        "message.target_agent": (str(first["agent_id"]), 0.93),
                    }
                ]
            )
            queued = await _send(client, bot["id"], "make the trip four days")
            assert queued["agent_id"] == first["agent_id"]
            assert queued["agent_id"] != second["agent_id"]
            await poll_rows(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id = ?",
                (queued["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
    finally:
        gate.release_all.set()
        _clear()


async def test_steer_enqueues_into_running_pydantic_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    pause = asyncio.Event()
    recorded = asyncio.Event()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}],
        pause=pause,
        recorded=recorded,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "draft the note")
            # The job row turns ``started`` before the runtime reaches the model,
            # so wait for the recorded request itself. The pause keeps the turn
            # open after this point for the steer message.
            await asyncio.wait_for(recorded.wait(), 2)
            assert len(model_request_payloads()) == 1
            _clear()
            _install(
                [
                    {
                        "message.intent": ("steer", 0.95),
                        "message.target_agent": (str(first["agent_id"]), 0.94),
                        "delivery.mode": ("steer", 0.92),
                    }
                ]
            )
            consumed = await _send(
                client, bot["id"], "steer-marker add a date", agent_id=first["agent_id"]
            )
            await _assert_consumed_turn_done(tmp_path, client, consumed["job_id"])
            pause.set()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (first["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
                timeout_s=3,
            )
            payloads = model_request_payloads()
            assert len(payloads) >= 2
            first_blob = str(payloads[0])
            later = "\n".join(str(item) for item in payloads[1:])
            assert "steer-marker" not in first_blob
            assert "steer-marker" in later
    finally:
        pause.set()
        _clear()


def _store_json_null(home: Path, turn_id: object) -> None:
    """Rewrite an empty archive the way hosts stored it before it became SQL NULL."""
    with sqlite3.connect(home / "sevn.db", timeout=10) as connection:
        changed = connection.execute(
            "UPDATE turns SET model_messages = 'null' WHERE id = ?",
            (turn_id,),
        )
        assert changed.rowcount == 1


@pytest.mark.parametrize("older_row", [False, True], ids=["new-row", "older-row"])
async def test_turn_after_a_steered_turn_keeps_the_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older_row: bool
) -> None:
    """The steering message has its own finished turn, which holds no model messages."""
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    pause = asyncio.Event()
    recorded = asyncio.Event()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}],
        pause=pause,
        recorded=recorded,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "opening-marker draft the note")
            lane = str(first["agent_id"])
            await asyncio.wait_for(recorded.wait(), 10)
            _clear()
            _install(
                [
                    {
                        "message.intent": ("steer", 0.95),
                        "message.target_agent": (lane, 0.94),
                        "delivery.mode": ("steer", 0.92),
                    },
                    {
                        "message.intent": ("follow_up", 0.95),
                        "message.target_agent": (lane, 0.94),
                    },
                ]
            )
            steered = await _send(client, bot["id"], "steer-marker add a date", agent_id=lane)
            await _assert_consumed_turn_done(tmp_path, client, steered["job_id"])
            pause.set()
            await _job_done(tmp_path, first["job_id"])
            if older_row:
                (row,) = fetch_all(
                    tmp_path,
                    "SELECT turns.id FROM turns, json_each(turns.job_ids) WHERE value = ?",
                    (steered["job_id"],),
                )
                await asyncio.to_thread(_store_json_null, tmp_path, row["id"])

            reset_model_requests()
            following = await _send(client, bot["id"], "next-marker shorten it", agent_id=lane)
            assert following["agent_id"] == lane
            await _job_done(tmp_path, following["job_id"])
            sent = str(model_request_payloads()[0]["messages"])
            assert "next-marker" in sent
            assert "opening-marker" in sent
            assert "steer-marker" in sent
    finally:
        pause.set()
        _clear()


async def _job_done(home: Path, job_id: object) -> None:
    await poll_rows(
        home,
        "SELECT status FROM jobs WHERE id = ?",
        (job_id,),
        lambda rows: bool(rows) and rows[0]["status"] == "done",
    )


async def _waiting_question(home: Path, bot_id: str) -> tuple[str, str]:
    """Spawn an agent whose turn waits on one question. Returns ``(agent_id, pending_id)``."""
    from sevn.domain.agents import AgentService
    from sevn.store.db import async_engine
    from sevn.store.models import PendingRequest
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from support.chat import insert_turn

    agent = await AgentService().spawn(bot_id=bot_id)
    await AgentService().set_status(agent.id, "waiting")
    turn_id = await insert_turn(
        home,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_id=mint_id("job_"),
        status="waiting",
        model_messages=[],
    )
    engine = async_engine(f"sqlite+aiosqlite:///{home / 'sevn.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    pending_id = mint_id("pend_")
    try:
        async with sessions() as session:
            session.add(
                PendingRequest(
                    id=pending_id,
                    turn_id=turn_id,
                    agent_id=agent.id,
                    kind="question",
                    tool_call_id=None,
                    payload={"text": "Which day?"},
                    answer=None,
                    status="waiting",
                    created_at=datetime.now(UTC),
                    resolved_at=None,
                )
            )
            await session.commit()
    finally:
        await engine.dispose()
    return agent.id, pending_id


async def test_answer_resolves_pending_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService

    load_modules("sevn.api.bots", "sevn.api.messages")
    await _quiet_worker()
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _create_bot(client)
        agent_id, pending_id = await _waiting_question(tmp_path, str(bot["id"]))
        await _send(client, bot["id"], "Tuesday")
        rows = fetch_all(
            tmp_path,
            "SELECT status, answer FROM pending_requests WHERE id = ?",
            (pending_id,),
        )
        assert rows[0]["status"] == "resolved"
        assert "Tuesday" in str(rows[0]["answer"])
        revived = await AgentService().get(agent_id)
        assert revived.status != "waiting"


async def test_send_to_lane_with_question_answers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deep-linked send carries ``agent_id``. It must answer, not queue behind the wait."""
    from sevn.domain.agents import AgentService

    load_modules("sevn.api.bots", "sevn.api.messages")
    await _quiet_worker()
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _create_bot(client)
        _other_id, other_pending = await _waiting_question(tmp_path, str(bot["id"]))
        agent_id, pending_id = await _waiting_question(tmp_path, str(bot["id"]))
        await _send(client, bot["id"], "Tuesday", agent_id=agent_id)
        rows = fetch_all(
            tmp_path,
            "SELECT id, status, answer FROM pending_requests",
        )
        by_id = {row["id"]: row for row in rows}
        assert by_id[pending_id]["status"] == "resolved"
        assert "Tuesday" in str(by_id[pending_id]["answer"])
        assert by_id[other_pending]["status"] == "waiting"
        revived = await AgentService().get(agent_id)
        assert revived.status != "waiting"


async def test_user_ask_answer_reaches_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    use_client(FakeJev(answers={}))
    use_model(
        function_model(
            [
                [
                    {
                        "kind": "tool",
                        "name": "user.ask",
                        "args": {"question": "Which day?"},
                    }
                ],
                [{"kind": "text", "text": "ok"}],
            ]
        )
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "book it")
            await poll_rows(
                tmp_path,
                "SELECT id FROM pending_requests WHERE agent_id = ? AND status = 'waiting'",
                (first["agent_id"],),
                lambda rows: bool(rows),
            )
            answer = await _send(client, bot["id"], "Tuesday")
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (answer["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            later = "\n".join(str(item) for item in model_request_payloads()[1:])
            assert "Tuesday" in later
            rows = fetch_all(
                tmp_path,
                "SELECT status FROM pending_requests WHERE agent_id = ?",
                (first["agent_id"],),
            )
            assert rows and all(row["status"] == "resolved" for row in rows)
    finally:
        _clear()


async def test_memory_saved_before_a_question_survives_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer runs as a new turn, so the question turn's staged save must commit."""
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    load_modules("sevn.api.bots", "sevn.api.messages")
    use_client(FakeJev(answers={}))
    use_model(
        function_model(
            [
                [
                    {
                        "kind": "tool",
                        "name": "memory.save",
                        "args": {"text": "meetings are on Tuesdays"},
                    },
                    {
                        "kind": "tool",
                        "name": "user.ask",
                        "args": {"question": "Which room?"},
                    },
                ],
                [{"kind": "text", "text": "ok"}],
            ]
        )
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "book it")
            await poll_rows(
                tmp_path,
                "SELECT id FROM pending_requests WHERE agent_id = ? AND status = 'waiting'",
                (first["agent_id"],),
                lambda rows: bool(rows),
            )
            answer = await _send(client, bot["id"], "Room 4")
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (answer["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            saved = fetch_all(tmp_path, "SELECT text FROM memories WHERE bot_id = ?", (bot["id"],))
            assert [row["text"] for row in saved] == ["meetings are on Tuesdays"]
    finally:
        _clear()


async def test_reroute_waits_for_a_slot_under_the_parallel_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start new on a queued message must not take a lane past max_parallel_agents."""
    from sevn.runtime.worker import bind

    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "1")
    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "keep writing")
            await gate.until(lambda: gate.active == 1)
            second = await _send(client, bot["id"], "/new another task")
            assert second["agent_id"] != first["agent_id"]
            message = fetch_all(
                tmp_path,
                "SELECT id FROM messages WHERE role = 'user' AND agent_id = ?",
                (second["agent_id"],),
            )
            frame, _earlier = await request(
                client,
                "messages.reroute",
                {"message_id": message[0]["id"], "new": True, "op_id": mint_id("op_")},
            )
            moved = ok(frame)
            held = fetch_all(tmp_path, "SELECT status FROM jobs WHERE id = ?", (second["job_id"],))
            assert held[0]["status"] == "queued"
            assert gate.max_active == 1
            gate.release_all.set()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (second["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            assert moved["agent_id"] not in (first["agent_id"], second["agent_id"])
            from sevn.domain.agents import AgentService

            target = await AgentService().get(str(moved["agent_id"]))
            assert target.title
            assert target.summary
            assert gate.max_active == 1
    finally:
        gate.release_all.set()
        _clear()


async def test_cancel_stops_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind

    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "keep writing")
            await gate.until(lambda: gate.active == 1)
            _clear()
            _install(
                [
                    {
                        "message.intent": ("cancel", 0.97),
                        "message.target_agent": (str(first["agent_id"]), 0.96),
                        "busy.policy": ("interrupt", 0.9),
                    }
                ]
            )
            consumed = await _send(client, bot["id"], "stop")
            await _assert_consumed_turn_done(tmp_path, client, consumed["job_id"])
            agent = await poll_agent(tmp_path, str(first["agent_id"]), "done")
            assert agent == "done"
            stopped = await AgentService().get(str(first["agent_id"]))
            assert stopped.status == "done"
    finally:
        gate.release_all.set()
        _clear()


async def poll_agent(home: Path, agent_id: str, status: str) -> str:
    rows = await poll_rows(
        home,
        "SELECT status FROM agents WHERE id = ?",
        (agent_id,),
        lambda found: bool(found) and found[0]["status"] == status,
    )
    return str(rows[0]["status"])


async def test_chit_chat_uses_toolless_ephemeral_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    tool_names: list[list[str]] = []

    async def respond(_messages: list[object], info: AgentInfo) -> ModelResponse:
        tool_names.append([tool.name for tool in info.function_tools])
        return ModelResponse(parts=[TextPart(content="hi there")])

    load_modules("sevn.api.bots", "sevn.api.messages")
    use_client(
        FakeJev(
            answers={
                "message.intent": ("chit_chat", 0.97),
                "message.target_agent": ("none", 0.9),
            }
        )
    )
    use_model(FunctionModel(respond, model_name="chit"))
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            sent = await _send(client, bot["id"], "good morning")
            await poll_agent(tmp_path, str(sent["agent_id"]), "done")
            assert tool_names
            assert tool_names[0] == []
    finally:
        _clear()


async def test_bot_cap_queues_new_agent_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.worker import bind

    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    home_config = '[secrets]\nbackend = "age-file"\n\n[bots]\nmax_parallel_agents = 1\n'
    (tmp_path / "config.toml").write_text(home_config, encoding="utf-8")
    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "1")
    _install(
        [
            {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)},
            {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)},
        ],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            await _send(client, bot["id"], "first task")
            await gate.until(lambda: gate.active == 1)
            await _send(client, bot["id"], "second task")
            await asyncio.sleep(0.05)
            assert gate.active == 1
            assert gate.max_active == 1
            queued = fetch_all(
                tmp_path,
                "SELECT status, agent_id FROM jobs ORDER BY created_at",
            )
            assert len(queued) == 2
            assert queued[1]["status"] == "queued"
            notices = _events(tmp_path, "job.queued")
            assert any(_ahead(row) == 1 for row in notices)
    finally:
        gate.release_all.set()
        _clear()


async def test_a_steered_turn_leaves_the_history_to_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The steering message has a finished turn of its own, but no archive."""
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    pause, recorded = asyncio.Event(), asyncio.Event()
    load_modules("sevn.api.bots", "sevn.api.messages")
    fresh = {"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}
    _install([fresh], pause=pause, recorded=recorded)
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "draft-marker the note")
            await asyncio.wait_for(recorded.wait(), 10)
            _clear()
            _install([{"message.intent": ("steer", 0.95), "delivery.mode": ("steer", 0.92)}])
            steer = await _send(
                client, bot["id"], "steer-marker add a date", agent_id=first["agent_id"]
            )
            await _assert_consumed_turn_done(tmp_path, client, steer["job_id"])
            pause.set()
            _install([fresh])
            last = await _send(client, bot["id"], "third-marker", agent_id=first["agent_id"])
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (last["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            sent = str(model_request_payloads()[-1]["messages"])
            assert "third-marker" in sent
            assert "draft-marker" in sent and "steer-marker" in sent
    finally:
        pause.set()
        _clear()


async def test_context_selection_applies_to_one_turn_and_preserves_archive(tmp_path, monkeypatch):
    from sevn.decisions.jev import use_client
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install([{}])
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            lane = await AgentService().spawn(
                str(bot["id"]), title="Write a checklist", summary="Release checklist"
            )
            await AgentService().spawn(str(bot["id"]), title="Sibling marker")
            for text, history in [
                ("old-marker", "full"),
                ("latest-marker", "full"),
                ("short-marker", "summary"),
                ("restore-marker", "full"),
            ]:
                use_client(
                    FakeJev(
                        answers={
                            "context.history": (history, 0.99),
                            "context.memory": ("skip", 0.99),
                            "context.siblings": ("exclude", 0.99),
                        }
                    )
                )
                sent = await _send(client, bot["id"], text, agent_id=lane.id)
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id = ?",
                    (sent["job_id"],),
                    lambda rows: bool(rows) and rows[0]["status"] == "done",
                )
            third, fourth = model_request_payloads()[-2:]
            assert "Release checklist" in str(third["instructions"])
            assert "Sibling marker" not in str(third["instructions"])
            prompts = [
                part["content"]
                for message in third["messages"]
                for part in message["parts"]
                if part["part_kind"] == "user-prompt"
            ]
            # The old prompt itself is gone. An excerpt may quote it, before the new text.
            assert not any(prompt.endswith("old-marker") for prompt in prompts)
            assert "latest-marker" in str(third["messages"])
            assert "old-marker" in str(fourth["messages"])
            assert "short-marker" in str(fourth["messages"])
    finally:
        _clear()


async def test_burst_before_pump_starts_keeps_queue_notice(tmp_path, monkeypatch):
    from sevn.decisions.jev import use_client
    from sevn.domain import routing

    monkeypatch.setattr(routing, "_start", lambda _: None)
    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "1")
    load_modules("sevn.api.bots", "sevn.api.messages")
    fake = FakeJev(answers={"delivery.mode": ("steer", 0.99)})
    use_client(fake)
    try:
        async with connected(tmp_path, monkeypatch) as (_, client):
            bot = await _create_bot(client)
            first = await _send(client, bot["id"], "/new first")
            await _send(client, bot["id"], "/new second")
            assert any(_ahead(row) == 1 for row in _events(tmp_path, "job.queued"))
            follow = await _send(client, bot["id"], "change the date", agent_id=first["agent_id"])
            assert "delivery.mode" in fake.requests[-1].questions
            (row,) = fetch_all(
                tmp_path,
                "SELECT d.outcome, d.answers, j.status FROM decision_log d "
                "JOIN jobs j ON j.route_decision_id = d.id WHERE j.id = ?",
                (follow["job_id"],),
            )
            assert (row["outcome"], row["status"]) == ("queued_steer", "queued")
            assert json.loads(row["answers"])["steer_injected"] is False
    finally:
        use_client(None)


def _ahead(row: dict[str, object]) -> object:
    payload = row.get("payload")
    if isinstance(payload, str):
        parsed = json.loads(payload)
        payload = parsed if isinstance(parsed, dict) else {}
    if not isinstance(payload, dict):
        return None
    if payload.get("ahead") is not None:
        return payload.get("ahead")
    notice = str(payload.get("notice") or "")
    if notice == "queued: 1 ahead":
        return 1
    return None


async def test_sibling_list_in_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind
    from support.canary import model_request_payloads

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install([{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}])
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            siblings: list[str] = []
            for index in range(11):
                agent = await AgentService().spawn(bot_id=str(bot["id"]))
                title = f"SIB-{index:02d}"
                siblings.append(title)
                with sqlite3.connect(tmp_path / "sevn.db") as connection:
                    connection.execute(
                        """
                        UPDATE agents
                        SET title = ?, status = 'idle', summary = 'sibling'
                        WHERE id = ?
                        """,
                        (title, agent.id),
                    )
                    connection.commit()
            sent = await _send(client, bot["id"], "do the current task")
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            blob = "\n".join(
                str(item.get("instructions") or "") for item in model_request_payloads()
            )
            present = [title for title in siblings if title in blob]
            assert len(present) == 10
            assert "idle" in blob
    finally:
        _clear()


async def test_idle_ttl_to_done_then_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from freezegun import freeze_time
    from sevn.domain.agents import expire_agents
    from sevn.runtime.worker import bind

    load_modules("sevn.api.bots", "sevn.api.messages")
    start = datetime(2026, 6, 1, tzinfo=UTC)
    _install([{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}])
    try:
        # tick=True keeps the monotonic clock moving so asyncio timers in the
        # status poll can fire; a frozen clock hangs the poll on a slow runner.
        with freeze_time(start, tick=True) as frozen:
            async with connected(tmp_path, monkeypatch) as (host, client):
                bind(host.hub)
                bot = await _create_bot(client)
                sent = await _send(client, bot["id"], "one note")
                # A newly spawned agent is already idle before its pump starts.
                # Wait for this job to finish before advancing its idle clock.
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id = ?",
                    (sent["job_id"],),
                    lambda rows: bool(rows) and rows[0]["status"] == "done",
                )
                await poll_agent(tmp_path, str(sent["agent_id"]), "idle")
                # idle_since is stamped after the turn ends, on a ticking clock, so
                # leave a wide margin past each deadline instead of one second.
                frozen.move_to(start + timedelta(hours=48))
                await expire_agents()
                assert await poll_agent(tmp_path, str(sent["agent_id"]), "done") == "done"
                frozen.move_to(start + timedelta(hours=48) + timedelta(days=8))
                await expire_agents()
                assert await poll_agent(tmp_path, str(sent["agent_id"]), "archived") == "archived"
    finally:
        _clear()


async def test_follow_up_revives_archived_agent_same_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind

    load_modules("sevn.api.bots", "sevn.api.messages")
    _install([{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}])
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            agent = await AgentService().spawn(bot_id=str(bot["id"]))
            thread_id = agent.thread_id
            with sqlite3.connect(tmp_path / "sevn.db") as connection:
                connection.execute(
                    "UPDATE agents SET status = 'archived', title = 'Invoice fix' WHERE id = ?",
                    (agent.id,),
                )
                connection.commit()
            _clear()
            _install(
                [
                    {
                        "message.intent": ("follow_up", 0.95),
                        "message.target_agent": (agent.id, 0.93),
                    }
                ]
            )
            sent = await _send(client, bot["id"], "add the receipt", agent_id=agent.id)
            assert sent["agent_id"] == agent.id
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            revived = await AgentService().get(agent.id)
            assert revived.thread_id == thread_id
            assert revived.status in {"idle", "running", "waiting"}
            stored = fetch_all(
                tmp_path,
                "SELECT thread_id, archived_at, status FROM agents WHERE id = ?",
                (agent.id,),
            )
            assert stored[0]["thread_id"] == thread_id
            assert stored[0]["archived_at"] is None
    finally:
        _clear()


async def test_reroute_before_start_moves_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService

    load_modules("sevn.api.bots", "sevn.api.messages")
    await _quiet_worker()
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _create_bot(client)
        target = await AgentService().spawn(bot_id=str(bot["id"]))
        sent = await _send(client, bot["id"], "put this on the invoice")
        message_id = _user_message_id(tmp_path, "put this on the invoice")
        moved, _earlier = await request(
            client,
            "messages.reroute",
            {
                "message_id": message_id,
                "agent_id": target.id,
                "op_id": mint_id("op_"),
            },
        )
        assert ok(moved)["agent_id"] == target.id
        jobs = fetch_all(
            tmp_path,
            "SELECT agent_id, status, started_at FROM jobs WHERE id = ?",
            (sent["job_id"],),
        )
        assert jobs[0]["agent_id"] == target.id
        assert jobs[0]["status"] == "queued"
        assert jobs[0]["started_at"] is None
        assert _events(tmp_path, "route.corrected")
        corrected = fetch_all(
            tmp_path,
            "SELECT corrected_to FROM decision_log WHERE corrected_to IS NOT NULL",
        )
        assert any(row["corrected_to"] == target.id for row in corrected)


async def test_reroute_new_starts_another_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.api.bots", "sevn.api.messages")
    await _quiet_worker()
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _create_bot(client)
        sent = await _send(client, bot["id"], "start this elsewhere")
        message_id = _user_message_id(tmp_path, "start this elsewhere")
        moved, _earlier = await request(
            client,
            "messages.reroute",
            {"message_id": message_id, "new": True, "op_id": mint_id("op_")},
        )
        body = ok(moved)
        assert body["agent_id"] != sent["agent_id"]
        jobs = fetch_all(
            tmp_path,
            "SELECT agent_id, status FROM jobs WHERE id = ?",
            (sent["job_id"],),
        )
        assert jobs[0]["agent_id"] == body["agent_id"]
        assert jobs[0]["status"] == "queued"
        assert _events(tmp_path, "route.corrected")


async def test_reroute_while_running_cancels_and_requeues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind

    gate = TurnGate()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install(
        [{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}],
        gate=gate,
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            target = await AgentService().spawn(bot_id=str(bot["id"]))
            sent = await _send(client, bot["id"], "write the long draft")
            await gate.until(lambda: gate.active == 1)
            message_id = _user_message_id(tmp_path, "write the long draft")
            moved, _earlier = await request(
                client,
                "messages.reroute",
                {"message_id": message_id, "agent_id": target.id, "op_id": mint_id("op_")},
            )
            body = ok(moved)
            assert body["agent_id"] == target.id
            jobs = await poll_rows(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: (
                    bool(rows)
                    and rows[0]["agent_id"] == target.id
                    and rows[0]["status"] in ("queued", "started", "done")
                ),
            )
            assert jobs[0]["status"] in ("queued", "started", "done")
            turns = fetch_all(
                tmp_path,
                "SELECT status FROM turns WHERE agent_id = ?",
                (sent["agent_id"],),
            )
            assert turns
            assert turns[0]["status"] == "cancelled"
            assert _events(tmp_path, "route.corrected")
            gate.release_all.set()
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            users = fetch_all(tmp_path, "SELECT id, agent_id FROM messages WHERE role = 'user'")
            assert [(row["id"], row["agent_id"]) for row in users] == [(message_id, target.id)]
    finally:
        gate.release_all.set()
        _clear()


def _user_message_id(home: Path, text: str) -> str:
    rows = fetch_all(home, "SELECT id, parts, role FROM messages")
    for row in rows:
        if row["role"] != "user":
            continue
        if text in str(row["parts"]):
            return str(row["id"])
    raise AssertionError(f"no user message containing {text!r}")


def _ask_then_ok(question: str) -> None:
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model

    use_client(FakeJev(answers={}))
    use_model(
        function_model(
            [
                [{"kind": "tool", "name": "user.ask", "args": {"question": question}}],
                [{"kind": "text", "text": "ok"}],
            ]
        )
    )


async def test_reroute_of_a_finished_message_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _install([{"message.intent": ("new_request", 0.95), "message.target_agent": ("none", 0.9)}])
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            sent = await _send(client, bot["id"], "send the invoice")
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            target = await AgentService().spawn(bot_id=str(bot["id"]))
            message_id = _user_message_id(tmp_path, "send the invoice")
            for params in (
                {"agent_id": target.id},
                {"new": True},
            ):
                moved, _earlier = await request(
                    client,
                    "messages.reroute",
                    {"message_id": message_id, "op_id": mint_id("op_"), **params},
                )
                assert moved.get("e", {}).get("code") == "invalid_params", moved
            await asyncio.sleep(0.2)
            jobs = fetch_all(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id = ?",
                (sent["job_id"],),
            )
            assert jobs[0]["agent_id"] == sent["agent_id"]
            assert jobs[0]["status"] == "done"
            assert (
                fetch_all(tmp_path, "SELECT id FROM turns WHERE agent_id = ?", (target.id,)) == []
            )
            assert not _events(tmp_path, "route.corrected")
    finally:
        _clear()


async def test_reroute_while_waiting_cancels_the_waiting_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.worker import bind

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _ask_then_ok("Which day?")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            sent = await _send(client, bot["id"], "book the room")
            await poll_rows(
                tmp_path,
                "SELECT id FROM pending_requests WHERE agent_id = ? AND status = 'waiting'",
                (sent["agent_id"],),
                lambda rows: bool(rows),
            )
            target = await AgentService().spawn(bot_id=str(bot["id"]))
            message_id = _user_message_id(tmp_path, "book the room")
            moved, _earlier = await request(
                client,
                "messages.reroute",
                {"message_id": message_id, "agent_id": target.id, "op_id": mint_id("op_")},
            )
            assert ok(moved)["agent_id"] == target.id
            await poll_rows(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id = ?",
                (sent["job_id"],),
                lambda rows: (
                    bool(rows) and rows[0]["agent_id"] == target.id and rows[0]["status"] == "done"
                ),
            )
            old_turns = fetch_all(
                tmp_path,
                "SELECT status FROM turns WHERE agent_id = ?",
                (sent["agent_id"],),
            )
            assert old_turns
            assert all(row["status"] != "waiting" for row in old_turns)
            pending = fetch_all(
                tmp_path,
                "SELECT status FROM pending_requests WHERE agent_id = ?",
                (sent["agent_id"],),
            )
            assert pending
            assert all(row["status"] == "resolved" for row in pending)
            old = fetch_all(tmp_path, "SELECT status FROM agents WHERE id = ?", (sent["agent_id"],))
            assert old[0]["status"] != "waiting"
            users = fetch_all(tmp_path, "SELECT id, agent_id FROM messages WHERE role = 'user'")
            assert [(row["id"], row["agent_id"]) for row in users] == [(message_id, target.id)]
    finally:
        _clear()


async def test_user_ask_question_is_in_the_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.worker import bind

    reset_model_requests()
    load_modules("sevn.api.bots", "sevn.api.messages")
    _ask_then_ok("Which day works for you?")
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            bot = await _create_bot(client)
            sent = await _send(client, bot["id"], "book the room")
            await poll_rows(
                tmp_path,
                "SELECT id FROM pending_requests WHERE agent_id = ? AND status = 'waiting'",
                (sent["agent_id"],),
                lambda rows: bool(rows),
            )
            # The tool writes the pending row mid-turn; the turn stores its
            # messages when it ends as waiting.
            await poll_rows(
                tmp_path,
                "SELECT id FROM messages WHERE agent_id = ? AND role = 'assistant'",
                (sent["agent_id"],),
                lambda rows: bool(rows),
            )
            listed, _earlier = await request(client, "messages.list", {"bot_id": bot["id"]})
            messages = ok(listed)["messages"]
            questions = [
                item
                for item in messages
                if item["role"] == "assistant"
                and item["agent_id"] == sent["agent_id"]
                and any(part.get("type") == "question" for part in item["parts"])
            ]
            assert len(questions) == 1
            part = next(p for p in questions[0]["parts"] if p.get("type") == "question")
            assert part["text"] == "Which day works for you?"
            assert part["pending_id"].startswith("pend_")
            assert any(
                p.get("type") == "text" and p.get("text") == "Which day works for you?"
                for p in questions[0]["parts"]
            )
    finally:
        _clear()


async def _assert_consumed_turn_done(home: Path, client: object, job_id: object) -> None:
    turns = fetch_all(home, "SELECT id, job_ids, status, finished_at FROM turns")
    turn = next(row for row in turns if job_id in json.loads(row["job_ids"]))
    assert turn["status"] == "done"
    assert turn["finished_at"] is not None
    snapshot = ok((await request(client, "turns.snapshot", {"turn_id": turn["id"]}))[0])
    assert snapshot["status"] == "done"
    cancelled = ok(
        (await request(client, "turns.cancel", {"turn_id": turn["id"], "op_id": mint_id("op_")}))[0]
    )
    assert cancelled["status"] == "done"
    assert fetch_all(home, "SELECT status FROM jobs WHERE id=?", (job_id,))[0]["status"] == "done"


async def test_off_menu_llm_route_still_starts_a_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model route with a sentence for an intent and an invented agent id is
    rejected. The message is stored and starts a new task instead of vanishing."""
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind
    from support.botcore import decision_text, set_provider_key

    text = "Take a photo with my phone's camera"
    load_modules("sevn.api.bots", "sevn.api.messages")
    use_client(FakeJev(answers={"message.intent": ("new_request", 0.1)}))
    use_model(
        function_model(
            [
                [{"kind": "text", "text": decision_text(text, "camera_agent", 0.95)}],
                [{"kind": "text", "text": "ok"}],
            ]
        )
    )
    try:
        async with connected(tmp_path, monkeypatch) as (host, client):
            bind(host.hub)
            set_provider_key()
            bot = await _create_bot(client)
            sent = await _send(client, bot["id"], text)
            agents = fetch_all(tmp_path, "SELECT id, bot_id FROM agents")
            assert [row["id"] for row in agents] == [sent["agent_id"]]
            messages = fetch_all(
                tmp_path, "SELECT agent_id, parts FROM messages WHERE role = 'user'"
            )
            assert len(messages) == 1
            assert messages[0]["agent_id"] == sent["agent_id"]
            assert text in str(messages[0]["parts"])
            paths = [row["path"] for row in fetch_all(tmp_path, "SELECT path FROM decision_log")]
            assert paths[-1] == "default"
            assert "llm" in paths
    finally:
        _clear()
