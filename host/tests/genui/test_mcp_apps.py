from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager

import pytest
from support.http_app import running_app

HTML = "<!doctype html><title>Fixture app</title>"
URI = "ui://fixture/panel"


async def store_fixture():
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.genui.mcp_apps import store_ui_resource

    bot = await BotService().create("MCP fixture")
    agent = await AgentService().spawn(bot.id)

    async def read_resource(uri: str) -> str:
        assert uri == URI
        return HTML

    return await store_ui_resource(uri=URI, agent_id=agent.id, read_resource=read_resource)


async def test_ui_resource_stored_as_attachment(tmp_path, monkeypatch):
    with running_app(tmp_path, monkeypatch) as (_, token, client):
        attachment = await store_fixture()
        login = client.get("/auth/login", params={"token": token})
        assert login.status_code in (302, 303, 307)
        response = client.get(f"/apps/{attachment.id}")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.text == HTML


async def test_apps_route_csp_sandbox(tmp_path, monkeypatch):
    with running_app(tmp_path, monkeypatch) as (_, token, client):
        attachment = await store_fixture()
        client.get("/auth/login", params={"token": token})
        response = client.get(f"/apps/{attachment.id}")
        assert response.status_code == 200
        policy = response.headers["content-security-policy"]
        sandbox = next(
            part.strip() for part in policy.split(";") if part.strip().startswith("sandbox")
        )
        assert set(sandbox.split()) == {"sandbox", "allow-scripts", "allow-forms"}


async def test_apps_route_requires_bot_visibility(tmp_path, monkeypatch):
    with running_app(tmp_path, monkeypatch) as (_, token, client):
        attachment = await store_fixture()
        path = f"/apps/{attachment.id}"
        denied = client.get(path)
        assert denied.status_code in (401, 403, 404)
        assert HTML not in denied.text
        client.get("/auth/login", params={"token": token})
        assert client.get(path).status_code == 200


@pytest.mark.parametrize("problem", ["timeout", "size"])
async def test_apps_resource_fetch_timeout_and_size_limit(tmp_path, monkeypatch, problem):
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.genui import mcp_apps
    from sevn.genui.mcp_apps import McpAppError

    async def read_resource(_uri: str) -> str:
        if problem == "timeout":
            await asyncio.sleep(10)
        return "x" * (2 * 1024 * 1024 + 1)

    with running_app(tmp_path, monkeypatch):
        bot = await BotService().create("MCP fixture")
        agent = await AgentService().spawn(bot.id)
        if problem == "timeout":
            monkeypatch.setattr(mcp_apps, "RESOURCE_TIMEOUT_S", 0.01)
        with pytest.raises(McpAppError) as caught:
            await mcp_apps.store_ui_resource(
                uri=URI, agent_id=agent.id, read_resource=read_resource
            )
        assert caught.value.code == ("app_timeout" if problem == "timeout" else "app_too_large")
        assert problem in str(caught.value).lower() or "large" in str(caught.value).lower()


@asynccontextmanager
async def panel_tool(tmp_path, monkeypatch):
    """A running turn that is allowed to call the real fixture server's ``panel`` tool."""
    import sys

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.mcp.toolsets import discover_tools
    from sevn.tools.registry import TurnDeps
    from support.chat import connected, insert_job, insert_turn, mint_id, ok, request
    from support.repo import repo_root

    async with connected(tmp_path, monkeypatch) as (_, client):
        import sevn.api.mcp as mcp_api

        assert mcp_api
        bot = await BotService().create("Fixture with MCP App")
        agent = await AgentService().spawn(bot.id)
        job = await insert_job(
            tmp_path, bot_id=bot.id, agent_id=agent.id, text="open app", status="started"
        )
        turn = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=job, status="running"
        )
        server = ok(
            (
                await request(
                    client,
                    "mcp.add",
                    {
                        "name": "fixture",
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [str(repo_root() / "host/tests/fakes/fake_mcp_app.py")],
                        "op_id": mint_id("op_"),
                    },
                )
            )[0]
        )
        ok(
            (
                await request(
                    client,
                    "mcp.allow",
                    {
                        "bot_id": bot.id,
                        "server_id": server["id"],
                        "op_id": mint_id("op_"),
                    },
                )
            )[0]
        )
        from sevn.mcp.registry import McpRegistry

        [allowed] = await McpRegistry().allowed(bot.id)
        tools = await discover_tools(bot.id, allowed, agent_id=agent.id)
        panel = next(tool for tool in tools if tool.name == "panel")
        yield panel, TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn)


async def test_registry_tool_result_attaches_real_mcp_resource(tmp_path, monkeypatch):
    from sevn.mcp.toolsets import call_remote
    from support.chat import fetch_all

    async with panel_tool(tmp_path, monkeypatch) as (panel, deps):
        result = await call_remote(deps.bot_id, panel, {}, deps=deps)
        assert "Opened the fixture panel" in result.model_dump_json()
        assert HTML not in result.model_dump_json()
        [entry] = fetch_all(tmp_path, "SELECT id, html FROM mcp_app_attachments")
        assert entry["html"] == HTML
        [message] = fetch_all(
            tmp_path, "SELECT parts FROM messages WHERE turn_id=?", (deps.turn_id,)
        )
        assert entry["id"] in message["parts"]


@pytest.mark.parametrize("problem", ["resource", "timeout", "database"])
async def test_app_failure_keeps_the_successful_tool_result(tmp_path, monkeypatch, problem):
    """The tool already ran: an error here would make the model run it a second time."""
    from sevn.genui import mcp_apps
    from sevn.log import logger
    from sevn.mcp import toolsets

    canary = secrets.token_urlsafe(24)
    real_store = toolsets.store_ui_resource

    async def read_app(_session, _uri):
        if problem == "timeout":
            await asyncio.sleep(10)
        raise RuntimeError(canary)

    async def store(**kwargs):
        if problem == "database":
            raise OSError(canary)
        return await real_store(**kwargs)

    async with panel_tool(tmp_path, monkeypatch) as (panel, deps):
        monkeypatch.setattr(mcp_apps, "RESOURCE_TIMEOUT_S", 0.05)
        monkeypatch.setattr(toolsets, "read_app", read_app)
        monkeypatch.setattr(toolsets, "store_ui_resource", store)
        lines = []
        sink = logger.add(lines.append, level="DEBUG")
        try:
            result = await toolsets.call_remote(deps.bot_id, panel, {}, deps=deps)
        finally:
            logger.remove(sink)
    assert not result.is_error
    assert "Opened the fixture panel" in result.model_dump_json()
    logged = "".join(lines)
    assert "MCP App" in logged
    assert canary not in logged


async def test_attachment_read_checks_session_message_and_bot(tmp_path, monkeypatch):
    from sevn.contracts.frames import Req
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.domain.session import open_session
    from sevn.genui.mcp_apps import store_ui_resource
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session
    from sevn.secrets.registry import scoped_secret
    from sevn.store.db import utcnow
    from sevn.store.models import McpAppAttachment, Turn, UiSurface

    with running_app(tmp_path, monkeypatch):
        bot = await BotService().create("Paired app fixture")
        agent = await AgentService().spawn(bot.id)
        async with open_session() as session:
            session.add(
                Turn(
                    id="turn_fixture",
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_ids=[],
                    status="done",
                    model="test",
                    usage={},
                    started_at=utcnow(),
                )
            )
            await session.commit()

        async def read_resource(_uri: str) -> str:
            return HTML

        attachment = await store_ui_resource(
            uri=URI, agent_id=agent.id, read_resource=read_resource, turn_id="turn_fixture"
        )
        async with open_session() as session:
            surface = await session.get(UiSurface, attachment.id)
            assert surface is not None
            message_id = surface.message_id

        async def read(scope="member", **overrides):
            ctx = Session.for_test(scope=scope, loopback=False, device_id="device_fixture")
            return await dispatch(
                ctx,
                Req(
                    t="req",
                    id="app_read",
                    m="apps.read",
                    p={
                        "bot_id": bot.id,
                        "message_id": message_id,
                        "attachment_id": attachment.id,
                        **overrides,
                    },
                ),
            )

        assert (await read()).r == {"html": HTML}
        denied = await read("read_only")
        assert denied.e is not None and denied.e.code == denied.e.message == "forbidden"
        for overrides in ({"bot_id": "wrong"}, {"message_id": "wrong"}, {"attachment_id": "wrong"}):
            missing = await read(**overrides)
            assert missing.e is not None
            assert (missing.e.code, missing.e.message) == ("app_not_found", "MCP App not found")
        orphan = await store_fixture()
        missing = await read(attachment_id=orphan.id)
        assert missing.e is not None and missing.e.code == "app_not_found"

        async def replace_html(value):
            async with open_session() as session:
                stored = await session.get(McpAppAttachment, attachment.id)
                assert stored is not None
                stored.html = value
                await session.commit()

        await replace_html("日" * 700_000)
        oversized = await read()
        assert oversized.e is not None and oversized.e.code == "app_too_large"
        canary = secrets.token_urlsafe(24)
        await replace_html(canary)
        with scoped_secret("canary", canary):
            denied = await read()
        assert denied.e is not None and denied.e.code == "app_invalid"
        assert canary not in denied.model_dump_json()
