"""Bot-managed creation, inherited policy, provenance, and retirement."""

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from support.chat import connected, error_body, fetch_all, load_modules, mint_id, ok, request


@asynccontextmanager
async def _owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **settings: object):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.tools.registry import TurnDeps

    async with connected(tmp_path, monkeypatch):
        bot = await BotService().create(
            "Creator", **({"approval_policy": "auto", "effort": "low"} | settings)
        )
        agent = await AgentService().spawn(bot.id)
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=mint_id("turn_"))
        yield bot, agent, deps


async def test_create_inherits_creator_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (creator, _, deps):
        child = await bot_create(deps, name="Child", title="A title", instructions="Review drafts")
        assert child.workspace_path != creator.workspace_path
        assert (child.runtime, child.model, child.effort) == (
            creator.runtime,
            creator.model,
            creator.effort,
        )
        assert child.access == creator.access


async def test_access_widening_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch, access="workspace") as (_, _, deps):
        with pytest.raises(DomainError, match="access") as caught:
            await bot_create(deps, name="Too wide", access="full")
        assert caught.value.code == "access_widening"


async def test_can_create_bots_false_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch, can_create_bots=False) as (_, _, deps):
        with pytest.raises(DomainError, match="creat") as caught:
            await bot_create(deps, name="Forbidden")
        assert caught.value.code == "forbidden"


@pytest.mark.parametrize(
    ("limit", "code", "detail"),
    [
        ("count", "bot_count_limit", "count"),
        ("depth", "creation_depth_limit", "depth"),
        ("rate", "rate_limited", "rate"),
    ],
)
async def test_max_count_depth_and_rate_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, code: str, detail: str
):
    from sevn.domain.bots import BotService
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (creator, _, deps):
        if limit == "count":
            for index in range(49):
                await BotService().create(f"existing-{index}")
        elif limit == "depth":
            with sqlite3.connect(tmp_path / "sevn.db") as db:
                db.execute("UPDATE bots SET creation_depth = 2 WHERE id = ?", (creator.id,))
        else:
            for index in range(5):
                await bot_create(deps, name=f"fresh-{index}")
        with pytest.raises(DomainError, match=detail) as caught:
            await bot_create(deps, name="Overflow")
        assert caught.value.code == code


async def test_ask_policy_creates_pending_approval_with_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from sevn.tools.bots import bot_create
    from sevn.tools.registry import TurnDeps
    from support.chat import insert_job, insert_turn

    async with _owner(tmp_path, monkeypatch, approval_policy="ask") as (bot, agent, _):
        job = await insert_job(tmp_path, bot_id=bot.id, agent_id=agent.id, text="create a bot")
        turn = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=job, status="running"
        )
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn)
        await bot_create(deps, name="Awaiting review", title="Review title", instructions="Work")
        rows = fetch_all(
            tmp_path, "SELECT kind, payload FROM pending_requests WHERE agent_id = ?", (agent.id,)
        )
        assert len(rows) == 1 and rows[0]["kind"] == "approval"
        profile = json.loads(rows[0]["payload"])["profile"]
        assert profile["name"] == "Awaiting review"
        assert profile["title"] == "Review title"
        assert not fetch_all(tmp_path, "SELECT id FROM bots WHERE name = 'Awaiting review'")


async def test_auto_policy_creates_and_notifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (_, _, deps):
        child = await bot_create(deps, name="Created")
        events = fetch_all(
            tmp_path, "SELECT type FROM events WHERE entity = ? ORDER BY seq", (child.id,)
        )
        assert "bot.updated" in {row["type"] for row in events}
        assert not fetch_all(
            tmp_path, "SELECT id FROM pending_requests WHERE agent_id = ?", (deps.agent_id,)
        )


async def test_provenance_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (creator, agent, deps):
        source = mint_id("msg_")
        child = await bot_create(deps, name="Provenance", source_message_id=source)
        row = fetch_all(
            tmp_path,
            "SELECT created_by, created_by_agent_id, created_from_message_id, creation_depth "
            "FROM bots WHERE id = ?",
            (child.id,),
        )[0]
        assert tuple(row) == (creator.id, agent.id, source, 1)


async def test_retire_only_own_creations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.bots import BotService
    from sevn.domain.errors import DomainError
    from sevn.tools.bots import bot_create, bot_retire

    async with _owner(tmp_path, monkeypatch) as (_, _, deps):
        child = await bot_create(deps, name="Child")
        peer = await BotService().create("Not a child")
        with pytest.raises(DomainError, match="creat") as caught:
            await bot_retire(deps, bot_id=peer.id)
        assert caught.value.code == "not_creator"
        await bot_retire(deps, bot_id=child.id)
        assert (await BotService().get(child.id)).paused is True
        assert (await BotService().get(peer.id)).paused is False


async def test_first_task_becomes_first_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (_, _, deps):
        child = await bot_create(deps, name="Assigned", first_task="Review a draft")
        jobs = fetch_all(
            tmp_path, "SELECT agent_id, text FROM jobs WHERE to_bot_id = ?", (child.id,)
        )
        assert len(jobs) == 1 and jobs[0]["agent_id"]
        assert jobs[0]["text"] == "Review a draft"


async def test_owner_approval_creates_one_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.tools.bots import bot_create
    from sevn.tools.registry import TurnDeps
    from support.chat import insert_job, insert_turn

    load_modules("sevn.api.pending")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await BotService().create("Creator", approval_policy="ask")
        agent = await AgentService().spawn(bot.id)
        job = await insert_job(tmp_path, bot_id=bot.id, agent_id=agent.id, text="create a bot")
        turn = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=job, status="running"
        )
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn)
        proposal = await bot_create(deps, name="Reviewed", first_task="Build a draft")
        assert proposal.profile.name == "Reviewed"
        params = {"pending_id": proposal.pending_id, "answer": "approve"}
        accepted, _ = await request(client, "pending.answer", params | {"op_id": mint_id("op_")})
        assert ok(accepted)["status"] == "resolved"
        repeat, _ = await request(client, "pending.answer", params | {"op_id": mint_id("op_")})
        assert error_body(repeat)["code"] == "pending_resolved"
        rows = fetch_all(tmp_path, "SELECT id FROM bots WHERE name = 'Reviewed'")
        assert len(rows) == 1
        jobs = fetch_all(tmp_path, "SELECT text FROM jobs WHERE to_bot_id = ?", (rows[0]["id"],))
        assert [row["text"] for row in jobs] == ["Build a draft"]


async def test_child_setup_commits_with_first_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.routines import RoutineService
    from sevn.memory.store import MemoryStore
    from sevn.skills.library import SkillLibrary
    from sevn.tools.bot_profiles import SeedRoutine
    from sevn.tools.bots import bot_create
    from sevn.tools.registry import register_feature_tools, tool_functions, toolsets_for

    async with _owner(tmp_path, monkeypatch) as (creator, _, deps):
        child = await bot_create(
            deps,
            name="Child with setup",
            skills=["pdf"],
            routines=[SeedRoutine(name="Brief", schedule="0 * * * *", text="Write brief")],
            seed_memories=["Prefer concise drafts"],
            first_task="Build a draft",
        )
        assert next(
            item for item in await SkillLibrary().entries(child) if item.spec.name == "pdf"
        ).enabled
        assert [routine.name for routine in await RoutineService().list(child.id)] == ["Brief"]
        assert [record.text for record in await MemoryStore().search(child.id, "concise")] == [
            "Prefer concise drafts"
        ]
        assert fetch_all(tmp_path, "SELECT id FROM jobs WHERE to_bot_id = ?", (child.id,))
        register_feature_tools()
        registered = next(item for item in toolsets_for(creator) if item.name == "bot_provisioning")
        update = dict(tool_functions(registered.factory(deps)))["bot.update"]
        changed = await update(
            bot_id=child.id,
            title="Updated",
            skills=["defuddle"],
            routines=[SeedRoutine(name="Follow up", schedule="0 6 * * *", text="Follow up")],
        )
        assert changed["title"] == "Updated"
        assert next(
            item for item in await SkillLibrary().entries(child) if item.spec.name == "defuddle"
        ).enabled
        assert {routine.name for routine in await RoutineService().list(child.id)} == {
            "Brief",
            "Follow up",
        }


async def test_invalid_child_setup_leaves_no_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.errors import DomainError
    from sevn.tools.bot_profiles import SeedRoutine
    from sevn.tools.bots import bot_create

    async with _owner(tmp_path, monkeypatch) as (_, _, deps):
        with pytest.raises(DomainError, match="schedule") as caught:
            await bot_create(
                deps,
                name="Invalid setup",
                routines=[SeedRoutine(name="Brief", schedule="invalid", text="Write brief")],
                first_task="Build a draft",
            )
        assert caught.value.code == "invalid_params"
        assert not fetch_all(tmp_path, "SELECT id FROM bots WHERE name = 'Invalid setup'")
