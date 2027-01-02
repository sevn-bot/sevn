"""Integration tests use RPC, the live scheduler tick, and the on-disk database."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path

import pytest
from support.chat import fetch_all
from support.routines import call

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


async def tick(host: object, moment: datetime = NOW) -> list[str]:
    from sevn.domain.routines import run_due

    return await run_due(host.hub, now=moment)


async def create(session: tuple, **options: object) -> str:
    from sevn.domain.session import open_session
    from sevn.store.models import Routine

    _, client, bot_id = session
    fields: dict[str, object] = {
        "name": "Hourly review",
        "text": "Check for changes.",
        "timezone": "UTC",
        "trigger_kind": "interval",
        "interval_s": 3600,
    }
    fields.update(options)
    routine = await call(client, "routines.create", bot_id=bot_id, **fields)
    async with open_session() as db:
        row = await db.get(Routine, routine["id"])
        assert row is not None
        row.next_run = NOW - timedelta(hours=2, minutes=1)
        if options.get("trigger_kind") == "once":
            row.next_run = datetime.fromisoformat(str(options["once_at"]))
        await db.commit()
    return routine["id"]


def history(home: Path, routine_id: str) -> list:
    return fetch_all(home, "SELECT * FROM routine_runs WHERE routine_id=?", (routine_id,))


async def test_due_routine_creates_job_new_agent(routines_session: tuple, tmp_path: Path) -> None:
    host, _, _ = routines_session
    routine_id = await create(routines_session)
    assert len(await tick(host)) == 1
    (run,) = history(tmp_path, routine_id)
    (row,) = fetch_all(
        tmp_path, "SELECT origin, routine_id, agent_id FROM jobs WHERE id=?", (run["job_id"],)
    )
    assert (row["origin"], row["routine_id"], row["agent_id"]) == (
        "routine",
        routine_id,
        run["agent_id"],
    )
    assert await tick(host) == []


async def test_paused_during_route_selection_leaves_no_lane(
    routines_session: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.domain.routines import RoutineService
    from sevn.routines import service

    host, _, bot_id = routines_session
    routine_id = await create(routines_session)
    original_route = service.route

    async def pause_before_claim(message: object, source: str) -> object:
        decision = await original_route(message, source)
        await RoutineService().pause(routine_id)
        return decision

    monkeypatch.setattr(service, "route", pause_before_claim)
    assert await tick(host) == []
    assert not fetch_all(tmp_path, "SELECT id FROM jobs WHERE routine_id=?", (routine_id,))
    assert not fetch_all(tmp_path, "SELECT id FROM agents WHERE bot_id=?", (bot_id,))
    assert not fetch_all(tmp_path, "SELECT id FROM threads WHERE bot_id=?", (bot_id,))


async def test_continue_agent_targets_that_agent(routines_session: tuple, tmp_path: Path) -> None:
    from sevn.domain.agents import AgentService

    host, _, bot_id = routines_session
    agent = await AgentService().spawn(bot_id, title="Continuation", summary="Routine lane")
    routine_id = await create(routines_session, continue_agent_id=agent.id)
    assert len(await tick(host)) == 1
    assert history(tmp_path, routine_id)[0]["agent_id"] == agent.id
    assert len(fetch_all(tmp_path, "SELECT id FROM agents WHERE bot_id=?", (bot_id,))) == 1


async def test_scheduler_wakes_on_change(routines_session: tuple) -> None:
    module = import_module("sevn.routines.scheduler")
    host, client, bot_id = routines_session
    waiting = asyncio.Event()
    advanced = asyncio.Event()

    class Clock:
        def now(self) -> datetime:
            return NOW

        async def wait_until(self, deadline: datetime | None, changed: asyncio.Event) -> None:
            if deadline is None:
                waiting.set()
                await changed.wait()
            else:
                advanced.set()
                await changed.wait()

    scheduler = module.Scheduler(host.hub, clock=Clock())
    runner = asyncio.create_task(scheduler.run())
    try:
        async with asyncio.timeout(2):
            await waiting.wait()
            await call(
                client,
                "routines.create",
                bot_id=bot_id,
                name="Future",
                text="Check.",
                schedule="0 0 1 1 *",
            )
            await advanced.wait()
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


async def test_routine_written_without_a_wake_still_runs(
    routines_session: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sevn routine create`` runs in its own process, so it cannot wake this scheduler."""
    from sevn.domain.routines import RoutineService

    module = import_module("sevn.routines.scheduler")
    monkeypatch.setattr(module, "POLL_S", 0.05, raising=False)
    host, _, bot_id = routines_session
    sleeping = asyncio.Event()

    class Clock(module.SystemClock):
        async def wait_until(self, deadline: datetime | None, changed: asyncio.Event) -> None:
            sleeping.set()
            await super().wait_until(deadline, changed)

    runner = asyncio.create_task(module.Scheduler(host.hub, clock=Clock()).run())
    try:
        async with asyncio.timeout(15):
            await sleeping.wait()
            record = await RoutineService().create(
                bot_id,
                name="From the CLI",
                text="Check.",
                schedule="",
                timezone="UTC",
                trigger_kind="once",
                once_at=datetime.now(UTC) + timedelta(seconds=1),
            )
            while not history(tmp_path, record.id):  # noqa: ASYNC110 — the run is only in the database
                await asyncio.sleep(0.02)
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


@pytest.mark.parametrize(("policy", "expected_jobs"), [("run_once", 1), ("skip", 0)])
async def test_missed_interval_advances(
    routines_session: tuple,
    tmp_path: Path,
    policy: str,
    expected_jobs: int,
) -> None:
    host, _, _ = routines_session
    routine_id = await create(routines_session, missed_policy=policy)
    assert len(await tick(host)) == expected_jobs
    rows = fetch_all(tmp_path, "SELECT next_run FROM routines WHERE id=?", (routine_id,))
    assert datetime.fromisoformat(rows[0]["next_run"]).replace(tzinfo=UTC) == NOW + timedelta(
        minutes=59
    )
    (missed,) = fetch_all(
        tmp_path,
        "SELECT payload FROM events WHERE type='routine.missed' AND entity=?",
        (routine_id,),
    )
    assert json.loads(missed["payload"])["count"] == 3


async def test_missed_multiple_slots_run_once_latest(
    routines_session: tuple, tmp_path: Path
) -> None:
    host, _, _ = routines_session
    routine_id = await create(routines_session, missed_policy="run_once")
    assert len(await tick(host)) == 1
    (run,) = history(tmp_path, routine_id)
    assert datetime.fromisoformat(run["scheduled_for"]).replace(tzinfo=UTC) == NOW - timedelta(
        minutes=1
    )


@pytest.mark.parametrize(("policy", "expected_jobs"), [("run_once", 1), ("skip", 0)])
async def test_missed_once_routine_run_once_or_disabled_on_skip(
    routines_session: tuple,
    tmp_path: Path,
    policy: str,
    expected_jobs: int,
) -> None:
    host, _, _ = routines_session
    routine_id = await create(
        routines_session,
        trigger_kind="once",
        interval_s=None,
        once_at=(NOW - timedelta(hours=1)).isoformat(),
        missed_policy=policy,
    )
    assert len(await tick(host)) == expected_jobs
    assert await tick(host, NOW + timedelta(days=1)) == []
    (row,) = fetch_all(tmp_path, "SELECT status, next_run FROM routines WHERE id=?", (routine_id,))
    assert row["next_run"] is None
    if policy == "skip":
        assert row["status"] != "active"


async def test_pause_sets_paused_reason_user_and_resume_clears(routines_session: tuple) -> None:
    _, client, _ = routines_session
    routine_id = await create(routines_session)
    paused = await call(client, "routines.pause", routine_id=routine_id)
    assert paused["paused_reason"] == "user" and paused["enabled"] is False
    resumed = await call(client, "routines.resume", routine_id=routine_id)
    assert resumed["paused_reason"] is None and resumed["enabled"] is True


def test_migrations_single_head() -> None:
    from alembic.script import ScriptDirectory
    from sevn.store.db import _alembic_config
    from support.migrations import down_revision_of, script_head

    # K-MIG: a later plan's migration may follow 0016_routines, so pin the chain, not the head.
    script = ScriptDirectory.from_config(_alembic_config())
    history = {revision.revision for revision in script.walk_revisions(head=script_head())}
    assert "0016_routines" in history
    assert down_revision_of("0016_routines") == "0015_genui_secrets"


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    import sqlite3

    from alembic import command
    from sevn.store.db import _alembic_config

    path = tmp_path / "legacy.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "0012_routing_usage")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("""
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'on_request', 'bots/fixture', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """)
        db.execute("""
            INSERT INTO routines (id, bot_id, name, schedule, timezone, text, status,
                paused_reason, created_at, updated_at)
            VALUES ('rtn_fixture','bot_fixture','Existing scan','0 8 * * *',
                'Europe/Amsterdam','Scan the inbox','paused','user',
                '2026-01-01 09:00:00','2026-01-01 09:00:00')
            """)
        db.execute("""
            INSERT INTO jobs (id, to_bot_id, origin, text, attachments, expects_reply, hop,
                status, routine_id, silent, created_at)
            VALUES ('job_fixture', 'bot_fixture', 'routine', 'Scan the inbox', '[]', 1, 0,
                'done', 'rtn_fixture', 1, '2026-01-01 09:00:00')
            """)
    command.upgrade(config, "0015_genui_secrets")
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        row = db.execute("""
            SELECT id, schedule, timezone, text, status, paused_reason, trigger_kind, missed_policy
            FROM routines WHERE id='rtn_fixture'
            """).fetchone()
        assert row == (
            "rtn_fixture",
            "0 8 * * *",
            "Europe/Amsterdam",
            "Scan the inbox",
            "paused",
            "user",
            "cron",
            "run_once",
        )
        job = db.execute("SELECT routine_id, silent FROM jobs WHERE id='job_fixture'").fetchone()
        assert job == ("rtn_fixture", 1)


def test_one_host_budget_per_period(routines_session: tuple, tmp_path: Path) -> None:
    import sqlite3

    with sqlite3.connect(tmp_path / "sevn.db") as db:
        sql = (
            "INSERT INTO budgets (id, scope, period, limit_usd, created_at) "
            "VALUES (?, 'host', 'month', 5, ?)"
        )
        db.execute(sql, ("first", NOW.isoformat()))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            db.execute(sql, ("duplicate", NOW.isoformat()))


@pytest.mark.parametrize(("scope", "bot_id"), [("host", "bot_wrong"), ("bot", None)])
def test_budget_scope_matches_bot_id(
    routines_session: tuple,
    tmp_path: Path,
    scope: str,
    bot_id: str | None,
) -> None:
    import sqlite3

    with (
        sqlite3.connect(tmp_path / "sevn.db") as db,
        pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"),
    ):
        db.execute(
            "INSERT INTO budgets (id, scope, bot_id, period, limit_usd, created_at) "
            "VALUES (?, ?, ?, 'day', 5, ?)",
            ("bad", scope, bot_id, NOW.isoformat()),
        )


async def await_event(client: object, kind: str, job_id: str) -> None:
    from support.memory import recv_frame

    async with asyncio.timeout(3):
        while True:
            frame = await recv_frame(client)
            if frame.get("k") == kind and frame["d"].get("job_id") == job_id:
                return


@pytest.mark.parametrize("mode", ["tool", "judge", "manual", "useful"])
async def test_run_visibility_and_history(
    routines_session: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from fakes.models import function_model
    from sevn.contracts.events import AGUI_CAP
    from sevn.decisions import jev, registry
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind
    from support.chat import drain
    from support.genui import caps_session

    host, client, bot_id = routines_session
    observer = await caps_session(host, [AGUI_CAP])
    bind(host.hub)
    routine_id = await create(routines_session)
    replies = [[{"kind": "text", "text": "Finished the review."}]]
    if mode == "tool":
        replies.insert(0, [{"kind": "tool", "name": "routine.no_update", "args": {}}])

    async def judge(point: str, _question: str, _text: str) -> float | None:
        return 0.1 if point == "routine.silent" and mode in {"manual", "judge"} else None

    monkeypatch.setattr(jev, "noul_score", judge)
    monkeypatch.setattr(registry, "noul_score", judge)
    use_model(function_model(replies))
    try:
        if mode == "manual":
            job_id = (await call(client, "routines.test", routine_id=routine_id))["job_id"]
        else:
            (job_id,) = await tick(host)
        await await_event(client, "job.done", job_id)
        (run,) = history(tmp_path, routine_id)
        quiet = mode in {"tool", "judge"}
        assert run["status"] == "done" and run["silent"] == quiet
        assert run["useful"] == (not quiet) and run["cost_usd"] is None
        (row,) = fetch_all(
            tmp_path, "SELECT last_run_at,last_useful_at FROM routines WHERE id=?", (routine_id,)
        )
        assert row["last_run_at"] is not None
        assert (row["last_useful_at"] is None) == quiet
        (message,) = fetch_all(tmp_path, "SELECT hidden FROM messages WHERE role='assistant'")
        assert message["hidden"] == quiet
        listed = await call(client, "messages.list", mutating=False, bot_id=bot_id)
        assert any(item["role"] == "assistant" for item in listed["messages"]) != quiet
        assert not quiet or not fetch_all(tmp_path, "SELECT 1 FROM events WHERE type='notify'")
        if quiet:
            frames = await drain(observer)
            assert any(frame.get("k") == "RUN_STARTED" for frame in frames)
            assert not {
                "TEXT_MESSAGE_START",
                "TEXT_MESSAGE_CONTENT",
                "TEXT_MESSAGE_END",
            }.intersection(frame.get("k") for frame in frames)

    finally:
        use_model(None)


async def test_failed_run_records_error_and_keeps_schedule(
    routines_session: tuple,
    tmp_path: Path,
) -> None:
    from pydantic_ai.models.function import FunctionModel
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    host, client, _ = routines_session
    bind(host.hub)
    routine_id = await create(routines_session)

    def fail(*_args: object) -> object:
        raise RuntimeError("deterministic test failure")

    use_model(FunctionModel(fail))
    try:
        for step in range(3):
            (job_id,) = await tick(host, NOW + timedelta(hours=step))
            await await_event(client, "job.done", job_id)
        runs = history(tmp_path, routine_id)
        assert len(runs) == 3
        assert all(run["status"] == "failed" and not run["useful"] for run in runs)
        errors = [json.loads(run["error"]) for run in runs]
        assert all(error["code"] and error["message"] for error in errors)
        (row,) = fetch_all(
            tmp_path, "SELECT status,next_run FROM routines WHERE id=?", (routine_id,)
        )
        assert row["status"] == "active"
        assert datetime.fromisoformat(row["next_run"]).replace(tzinfo=UTC) > NOW + timedelta(
            hours=2
        )
        events = fetch_all(
            tmp_path, "SELECT type FROM events WHERE type IN ('routine.failed','routine.failing')"
        )
        assert [row["type"] for row in events].count("routine.failed") == 3
        assert [row["type"] for row in events].count("routine.failing") == 1
    finally:
        use_model(None)


async def test_crash_marks_run_interrupted(routines_session: tuple, tmp_path: Path) -> None:
    from sevn.domain.session import open_session
    from sqlalchemy import text

    host, _, _ = routines_session
    routine_id = await create(routines_session)
    (job_id,) = await tick(host)
    async with open_session() as db:
        await db.execute(
            text("UPDATE routine_runs SET status='running' WHERE job_id=:job"), {"job": job_id}
        )
        await db.execute(text("UPDATE jobs SET status='running' WHERE id=:job"), {"job": job_id})
        await db.commit()
    scheduler = import_module("sevn.routines.scheduler")
    await scheduler.recover_interrupted(host.hub)
    (run,) = history(tmp_path, routine_id)
    assert run["status"] == "failed"
    assert json.loads(run["error"])["code"] == "interrupted"


@pytest.mark.parametrize(("earlier_cost", "expected"), [(None, None), (0.25, 0.75)])
async def test_run_cost_null_when_any_turn_cost_unknown(
    routines_session: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    earlier_cost: float | None,
    expected: float | None,
) -> None:
    from fakes.models import function_model
    from sevn.domain.session import open_session
    from sevn.runtime.models import use_model
    from sevn.runtime.runtimes import pydantic_ai
    from sevn.runtime.worker import bind
    from sevn.store.models import Turn
    from support.chat import insert_turn

    host, client, _ = routines_session
    routine_id = await create(routines_session)
    (job_id,) = await tick(host)
    (run,) = history(tmp_path, routine_id)
    agent_id = run["agent_id"]
    (agent,) = fetch_all(tmp_path, "SELECT thread_id FROM agents WHERE id=?", (agent_id,))
    previous = await insert_turn(
        tmp_path,
        agent_id=agent_id,
        thread_id=agent["thread_id"],
        job_id=job_id,
        status="done",
    )
    async with open_session() as db:
        turn = await db.get(Turn, previous)
        assert turn is not None
        turn.usage = {"cost_usd": earlier_cost}
        await db.commit()
    monkeypatch.setattr(pydantic_ai, "_usage", lambda *_args: {"cost_usd": 0.5})
    use_model(function_model([[{"kind": "text", "text": "Cost accounting check."}]]))
    try:
        bind(host.hub).kick(agent_id)
        await await_event(client, "job.done", job_id)
        (run,) = history(tmp_path, routine_id)
        assert run["status"] == "done"
        assert run["cost_usd"] == expected
    finally:
        use_model(None)
