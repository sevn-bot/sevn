from __future__ import annotations

import asyncio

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


async def test_registry_tool_result_attaches_real_mcp_resource(tmp_path, monkeypatch):
    import sys

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.mcp.toolsets import call_remote, discover_tools
    from sevn.tools.registry import TurnDeps
    from support.chat import connected, fetch_all, insert_job, insert_turn, mint_id, ok, request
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
        result = await call_remote(
            bot.id, panel, {}, deps=TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn)
        )
        assert "Opened the fixture panel" in result.model_dump_json()
        assert HTML not in result.model_dump_json()
        [entry] = fetch_all(tmp_path, "SELECT id, html FROM mcp_app_attachments")
        assert entry["html"] == HTML
        [message] = fetch_all(tmp_path, "SELECT parts FROM messages WHERE turn_id=?", (turn,))
        assert entry["id"] in message["parts"]
