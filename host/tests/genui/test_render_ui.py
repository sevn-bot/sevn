from __future__ import annotations

import json

import pytest
from support.chat import (
    connected,
    drain,
    error_body,
    fetch_all,
    insert_job,
    insert_turn,
    mint_id,
    ok,
    poll_rows,
    request,
)
from support.genui import (
    caps_session,
    mcp_tools,
    messages,
    scripted_turn,
    start_turn,
    wait_for_event,
)
from support.migrations import down_revision_of, revision_ending, script_head
from support.tool_names import provider_view


def render_call(payload):
    return ("render_ui", {"surface_id": "example", "messages": payload})


async def finish(home, job_id):
    await poll_rows(
        home,
        "SELECT status FROM jobs WHERE id=?",
        (job_id,),
        lambda rows: bool(rows) and rows[0]["status"] == "done",
    )


async def action(client, name="confirm", data=None):
    params = {"surface_id": "example", "action": name, "data": data or {}, "op_id": mint_id("op_")}
    return (await request(client, "ui.action", params))[0]


async def test_valid_surface_stored_and_emitted(tmp_path, monkeypatch):
    expected = messages()
    async with connected(tmp_path, monkeypatch) as (host, client):
        observer = await caps_session(host, [])
        with scripted_turn(render_call(expected)) as results:
            _, job_id = await start_turn(host, client)
            frame = await wait_for_event(observer, "ui.surface")
            await finish(tmp_path, job_id)
        assert frame["d"] == {"surface_id": "example", "version": 1, "messages": expected}
        [row] = fetch_all(tmp_path, "SELECT version, id, message_id FROM ui_surfaces")
        assert (row["id"], row["version"]) == ("example", 1)
        assert row["message_id"]
        assert results[-1].content == {"surface_id": "example", "version": 1}


@pytest.mark.parametrize("bad_kind", ["unknown_component", "component_limit_200"])
async def test_invalid_component_rejected_with_paths(tmp_path, monkeypatch, bad_kind):
    payload = messages(count=201 if bad_kind == "component_limit_200" else 2)
    if bad_kind == "unknown_component":
        payload[1]["updateComponents"]["components"][1]["component"] = "Unregistered"
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(render_call(payload)) as results:
            _, job_id = await start_turn(host, client)
            await finish(tmp_path, job_id)
        returned = str([result.content for result in results])
        assert "invalid_ui" in returned
        assert "components" in returned
        if bad_kind == "component_limit_200":
            assert "200" in returned
        assert not fetch_all(tmp_path, "SELECT id FROM ui_surfaces")


async def test_incremental_update_bumps_version(tmp_path, monkeypatch):
    update = messages("Updated")[1:]
    async with connected(tmp_path, monkeypatch) as (host, client):
        observer = await caps_session(host, [])
        with scripted_turn(render_call(messages()), render_call(update)) as results:
            _, job_id = await start_turn(host, client)
            first = await wait_for_event(observer, "ui.surface")
            second = await wait_for_event(observer, "ui.surface")
            await finish(tmp_path, job_id)
        assert [first["d"]["version"], second["d"]["version"]] == [1, 2]
        assert second["d"]["messages"] == update
        assert results[-1].content == {"surface_id": "example", "version": 2}
        [row] = fetch_all(tmp_path, "SELECT version, state FROM ui_surfaces")
        assert row["version"] == 2
        assert "Updated" in json.dumps(json.loads(row["state"]))


async def test_ui_action_creates_job_for_owner(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(render_call(messages())):
            bot_id, job_id = await start_turn(host, client)
            await finish(tmp_path, job_id)
        with scripted_turn():
            ok(await action(client, data={"choice": 3}))
            [row] = await poll_rows(
                tmp_path, "SELECT to_bot_id, origin, text FROM jobs WHERE origin=?", ("ui",), bool
            )
        assert row["to_bot_id"] == bot_id
        action_name, data = row["text"].split(" ", 1)
        assert action_name == "[ui:confirm]"
        assert json.loads(data) == {"choice": 3}


async def test_ui_action_resolves_waiting_tool(tmp_path, monkeypatch):
    call = ("user.ask", {"question": "Choose", "surface_id": "example"})
    async with connected(tmp_path, monkeypatch) as (host, client):
        observer = await caps_session(host, [])
        with scripted_turn(render_call(messages()), call) as results:
            _, job_id = await start_turn(host, client)
            await wait_for_event(observer, "pending.created")
            ok(await action(client, data={"answer": "yes"}))
            await finish(tmp_path, job_id)
        assert any(
            result.tool_name in provider_view("user.ask") and "yes" in str(result.content)
            for result in results
        )
        assert not fetch_all(tmp_path, "SELECT id FROM jobs WHERE origin=?", ("ui",))


@pytest.mark.parametrize(
    "caps,expected,excluded",
    [
        ([], ("turn.started", "turn.finished"), ("RUN_STARTED", "RUN_FINISHED")),
        pytest.param(
            ["agui_events"],
            ("RUN_STARTED", "RUN_FINISHED"),
            ("turn.started", "turn.finished"),
        ),
    ],
    ids=["old_event_names_without_agui_cap", "new_names_with_agui_cap"],
)
async def test_events_use_agui_names(tmp_path, monkeypatch, caps, expected, excluded):
    async with connected(tmp_path, monkeypatch) as (host, client):
        observer = await caps_session(host, caps)
        with scripted_turn():
            _, job_id = await start_turn(host, client)
            await finish(tmp_path, job_id)
        frames = await drain(observer)
        keys = [frame["k"] for frame in frames if "k" in frame]
        assert set(expected) <= set(keys)
        assert not set(excluded) & set(keys)
        replay = await caps_session(host, caps)
        replay_reply, queued = await request(replay, "sync.since", {"seq": 0})
        ok(replay_reply)
        replayed = queued + await drain(replay)
        assert set(expected) <= {frame["k"] for frame in replayed if "k" in frame}


async def test_ui_action_on_archived_surface_closed(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(render_call(messages())):
            _, job_id = await start_turn(host, client)
            await finish(tmp_path, job_id)
        [agent] = fetch_all(tmp_path, "SELECT agent_id FROM jobs WHERE id=?", (job_id,))
        from sevn.domain.agents import AgentService

        archived = await AgentService().set_status(agent["agent_id"], "archived")
        assert archived.status == "archived"
        error = error_body(await action(client))
        assert error["code"] == "surface_closed"
        assert "closed" in error["message"].lower()


def test_migrations_single_head():
    assert down_revision_of(revision_ending("genui_secrets")) == revision_ending("_host_control")
    assert script_head()


async def test_ui_action_forbidden_for_other_bot(tmp_path, monkeypatch):
    async def can_view_owned_bot(_session, _bot_id):
        return False

    monkeypatch.setattr("sevn.genui.actions.can_view_bot", can_view_owned_bot)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(render_call(messages())):
            _, job_id = await start_turn(host, client)
            await finish(tmp_path, job_id)
        error = error_body(await action(client))
        assert error["code"] == "forbidden"
        assert error["message"] == "forbidden"
        assert not fetch_all(tmp_path, "SELECT id FROM jobs WHERE origin=?", ("ui",))


async def test_upgrade_from_previous_head(tmp_path, monkeypatch):
    import asyncio
    import sqlite3

    from alembic import command
    from alembic.config import Config
    from sevn.domain.bots import BotService
    from sevn.store.db import upgrade
    from support.chat import arm_home
    from support.migrations import down_revision_of
    from support.repo import repo_root

    arm_home(monkeypatch, tmp_path)
    config = Config(str(repo_root() / "host/alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'sevn.db'}")
    parent = down_revision_of(revision_ending("genui_secrets"))
    await asyncio.to_thread(command.upgrade, config, parent)
    # The current ORM expects routines columns that this historical schema lacks.
    with sqlite3.connect(tmp_path / "sevn.db") as connection:
        connection.execute("""
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_genui_fixture', 'Migration fixture', '', '', '', '', 'pydantic_ai', '',
                'workspace', 'ask', 'bots/fixture', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """)
    await upgrade(f"sqlite+aiosqlite:///{tmp_path / 'sevn.db'}")
    assert (await BotService().get("bot_genui_fixture")).name == "Migration fixture"
    tables = fetch_all(tmp_path, "SELECT name FROM sqlite_master WHERE type=?", ("table",))
    assert "ui_surfaces" in {row["name"] for row in tables}


@pytest.mark.parametrize("runtime_name", ["claude", "codex", "opencode"])
async def test_render_ui_available_to_cli_via_bridge(tmp_path, monkeypatch, runtime_name):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.tools.registry import TurnDeps

    async with connected(tmp_path, monkeypatch):
        bot = await BotService().create("Bridge fixture", runtime=runtime_name)
        agent = await AgentService().spawn(bot.id)
        job_id = await insert_job(
            tmp_path, bot_id=bot.id, agent_id=agent.id, text="Fixture bridge call", status="started"
        )
        turn_id = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=job_id, status="running"
        )
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn_id)
        async with mcp_tools(deps) as mcp:
            listing = await mcp.list_tools()
            assert "render_ui" in {tool.name for tool in listing.tools}
            result = await mcp.call_tool("render_ui", render_call(messages())[1])
            assert not result.is_error
            assert "example" in result.model_dump_json()
        [row] = fetch_all(tmp_path, "SELECT agent_id FROM ui_surfaces WHERE id=?", ("example",))
        assert row["agent_id"] == agent.id
