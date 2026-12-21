"""Loopback bridge, registry, token handling, and the W2 migration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from fakes.fake_claude import FakeClaudeClient
from support.canary import canary
from support.chat import connected, error_body, fetch_all, load_modules, mint_id, ok, request
from support.migrations import down_revision_of, revision_ending, script_head
from support.repo import repo_root

FAKE = repo_root() / "host/tests/fakes/fake_mcp_0030.py"
MCP_SUFFIX = "_skills_mcp_bots"


async def _rpc(client: object, method: str, **params: object) -> dict:
    load_modules("sevn.api.bots")
    if method.startswith("mcp."):
        load_modules("sevn.api.mcp")
    # The MCP probe starts a fresh Python process and imports its SDK.
    response, _ = await request(client, method, params, timeout_s=10 if method == "mcp.test" else 2)
    return ok(response)


async def _bot(client: object, name: str, **params: object) -> dict:
    return await _rpc(client, "bots.create", name=name, op_id=mint_id("op_"), **params)


@asynccontextmanager
async def _bridge(agent: object, turn_id: str):
    from sevn.mcp_bridge.server import open_bridge
    from sevn.tools.registry import TurnDeps

    deps = TurnDeps(bot_id=agent.bot_id, agent_id=agent.id, turn_id=turn_id)
    async with open_bridge(deps) as bridge:
        yield bridge


@asynccontextmanager
async def _mcp_session(bridge: object, payloads: list[str] | None = None):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def record(response: httpx2.Response) -> None:
        if response.request.method != "POST":
            return
        await response.aread()
        if payloads is not None:
            payloads.append(response.request.content.decode())
            payloads.append(response.text)

    hooks = {"response": [record]} if payloads is not None else None
    async with (
        httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {bridge.bearer}"},
            event_hooks=hooks,
        ) as client,
        streamable_http_client(bridge.url, http_client=client) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


async def test_http_bridge_requires_session_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client, "Bridge")
        agent = await AgentService().spawn(bot["id"])
        async with _bridge(agent, mint_id("turn_")) as bridge, httpx.AsyncClient() as http:
            for headers in ({}, {"Authorization": "Bearer invalid"}):
                result = await http.post(bridge.url, headers=headers, json={})
                assert result.status_code == 401


async def test_native_mcp_bridge_excludes_host_admin_mutations(tmp_path, monkeypatch):
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client, "Registry")
        agent = await AgentService().spawn(bot["id"])
        async with _bridge(agent, mint_id("turn_")) as bridge, _mcp_session(bridge) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert "system.info" in names
            assert {"system.install", "system.service"}.isdisjoint(names)
            result = await session.call_tool(
                "system.install", {"manager": "pip", "packages": ["fixture"], "approved": True}
            )
            assert result.is_error
            assert "Unknown sevn tool" in result.model_dump_json()


async def test_bridge_lists_bot_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client, "Registry")
        agent = await AgentService().spawn(bot["id"])
        async with _bridge(agent, mint_id("turn_")) as bridge, _mcp_session(bridge) as session:
            listed = await session.list_tools()
            assert {"agent.list", "read_file", "shell"} <= {tool.name for tool in listed.tools}


async def test_bridge_refreshes_bot_switches_when_browser_turns_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client, "Bridge browser")
        agent = await AgentService().spawn(bot["id"])
        async with _bridge(agent, mint_id("turn_")) as bridge, _mcp_session(bridge) as session:
            before = {tool.name for tool in (await session.list_tools()).tools}
            assert "browser.open" in before
            await BotService().update(bot["id"], browser_enabled=False, fields={"browser_enabled"})
            after = {tool.name for tool in (await session.list_tools()).tools}
            assert "browser.open" not in after
            result = await session.call_tool("browser.open", {"url": "http://127.0.0.1/"})
            assert result.is_error


async def test_tool_call_runs_as_calling_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        own = await _bot(client, "Own")
        other = await _bot(client, "Other")
        agents = AgentService()
        caller = await agents.spawn(own["id"])
        sibling = await agents.spawn(own["id"])
        outsider = await agents.spawn(other["id"])
        async with _bridge(caller, mint_id("turn_")) as bridge, _mcp_session(bridge) as session:
            result = await session.call_tool("agent.list", {})
            assert result.is_error is False
            text = result.model_dump_json()
            assert caller.id in text and sibling.id in text
            assert outsider.id not in text


async def test_claude_gets_sdk_mcp_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.domain.agents import AgentService
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.claude import ClaudeRuntime

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client, "Claude", runtime="claude", access="full")
        await _rpc(client, "bots.update", bot_id=bot["id"], network="on", op_id=mint_id("op_"))
        agent = await AgentService().spawn(bot["id"])
        fake = FakeClaudeClient(
            script=[
                {"type": "system", "subtype": "init", "session_id": "test-claude"},
                {"type": "result", "usage": {}},
            ]
        )
        runtime = ClaudeRuntime(client=fake)
        try:
            await runtime.open(agent)
            turn = TurnContext(agent=agent, text="hello", turn_id=mint_id("turn_"))
            assert "turn_finished" in [event.kind async for event in runtime.run_turn(turn)]
            servers = fake.connects[-1]["mcp_servers"]
            assert servers["sevn"]["type"] == "sdk"
        finally:
            await runtime.close(agent.id)


async def _add_stdio(client: object, name: str, env_refs: dict[str, str] | None = None) -> str:
    server = await _rpc(
        client,
        "mcp.add",
        name=name,
        transport="stdio",
        command=sys.executable,
        args=[str(FAKE)],
        env_refs=env_refs or {},
        auth="secret_refs" if env_refs else "none",
        op_id=mint_id("op_"),
    )
    return str(server["id"])


async def test_mcp_test_method_reports_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with connected(tmp_path, monkeypatch) as (_, client):
        server_id = await _add_stdio(client, "fixture")
        result = await _rpc(client, "mcp.test", server_id=server_id)
        assert {tool["name"] for tool in result["tools"]} == {"fingerprint", "echo_value"}


async def test_registry_secrets_resolved_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.mcp.registry import McpRegistry

    async with connected(tmp_path, monkeypatch) as (_, client):
        with canary() as probe:
            bot = await _bot(client, "Allowed")
            server_id = await _add_stdio(
                client, "fixture", {"SEVN_TEST_MCP_VALUE": f"secret://{probe.name}"}
            )
            await _rpc(
                client, "mcp.allow", bot_id=bot["id"], server_id=server_id, op_id=mint_id("op_")
            )
            async with McpRegistry().open(bot["id"], server_id) as session:
                result = await session.call_tool("fingerprint", {})
            assert hashlib.sha256(probe.value.encode()).hexdigest() in result.model_dump_json()
            probe.assert_absent(probe.value)


async def test_bot_sees_only_allowed_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.mcp.registry import McpRegistry
    from sevn.mcp.toolsets import toolsets_for_bot

    async with connected(tmp_path, monkeypatch) as (_, client):
        allowed_bot = await _bot(client, "Allowed")
        denied_bot = await _bot(client, "Denied")
        allowed = await _add_stdio(client, "allowed")
        await _add_stdio(client, "unlisted")
        await _rpc(
            client, "mcp.allow", bot_id=allowed_bot["id"], server_id=allowed, op_id=mint_id("op_")
        )
        assert [server.name for server in await McpRegistry().allowed(allowed_bot["id"])] == [
            "allowed"
        ]
        assert set(await McpRegistry().cli_config(allowed_bot["id"])) == {"allowed"}
        assert not await McpRegistry().cli_config(denied_bot["id"])
        assert len(await toolsets_for_bot(allowed_bot["id"])) == 1
        assert not await toolsets_for_bot(denied_bot["id"])


async def test_bridge_payloads_canary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        with canary() as probe:
            from sevn.tools.registry import register_toolset, unregister_toolset

            def echo() -> str:
                return probe.value

            bot = await _bot(client, "Bridge capture")
            agent = await AgentService().spawn(bot["id"])
            register_toolset("w1-canary", lambda _deps: {"w1_echo": echo}, {"w1_echo"})
            try:
                payloads: list[str] = []
                async with (
                    _bridge(agent, mint_id("turn_")) as bridge,
                    _mcp_session(bridge, payloads) as session,
                ):
                    result = await session.call_tool("w1_echo", {})
                    assert f"«redacted:{probe.name}»" in result.model_dump_json()
                assert payloads
                assert all(probe.value not in payload for payload in payloads)
                probe.assert_absent(probe.value)
            finally:
                unregister_toolset("w1-canary")


def test_migrations_single_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory.from_config(Config(str(repo_root() / "host" / "alembic.ini")))
    history = {revision.revision for revision in scripts.walk_revisions(head=script_head())}
    assert revision_ending(MCP_SUFFIX) in history
    assert down_revision_of(revision_ending("_host_control")) == revision_ending(MCP_SUFFIX)
    assert script_head()


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    db = tmp_path / "sevn.db"
    revision = revision_ending(MCP_SUFFIX)
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(config, down_revision_of(revision))
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO events (seq, type, entity, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (1, "system.ping", "host", json.dumps({"sentinel": True}), "2026-12-01T10:00:00Z"),
        )
    command.upgrade(config, revision)
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (revision,)
        ]
        assert connection.execute("SELECT seq, type FROM events").fetchall() == [(1, "system.ping")]
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert {"mcp_servers", "bot_mcp_servers"} <= tables


async def test_tool_output_with_injected_secret_redacted_before_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes.models import function_model
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime
    from support.canary import model_request_payloads

    async with connected(tmp_path, monkeypatch) as (_, client):
        with canary() as probe:
            bot = await _bot(client, "Tool redaction")
            server_id = await _add_stdio(
                client, "fixture", {"SEVN_TEST_MCP_VALUE": f"secret://{probe.name}"}
            )
            await _rpc(
                client, "mcp.allow", bot_id=bot["id"], server_id=server_id, op_id=mint_id("op_")
            )
            agent = await AgentService().spawn(bot["id"])
            runtime = PydanticAIRuntime(
                model=function_model(
                    [
                        [
                            {
                                "kind": "tool",
                                "name": "search_tools",
                                "args": {"queries": ["echo_value"]},
                            }
                        ],
                        [{"kind": "tool", "name": "fixture_echo_value", "args": {}}],
                        [{"kind": "text", "text": "finished"}],
                    ],
                    model_name="w1_mcp_redaction",
                )
            )
            turn = TurnContext(
                agent=agent, bot=await BotService().get(bot["id"]), text="echo the fixture value"
            )
            assert "turn_finished" in [event.kind async for event in runtime.run_turn(turn)]
            sent = [
                payload
                for payload in model_request_payloads()
                if payload["model_name"] == "w1_mcp_redaction"
            ]
            assert f"«redacted:{probe.name}»" in repr(sent)
            probe.assert_absent(probe.value)


async def _oauth_server(client: object) -> str:
    server = await _rpc(
        client,
        "mcp.add",
        name="OAuth fixture",
        transport="http",
        url="https://provider.invalid/mcp",
        auth="oauth",
        op_id=mint_id("op_"),
    )
    return str(server["id"])


def _oauth_provider(monkeypatch: pytest.MonkeyPatch):
    import secrets

    from sevn.mcp import registry

    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    exchanges: list[dict[str, list[str]]] = []
    device_code = secrets.token_urlsafe(32)

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://provider.invalid/mcp",
                    "authorization_servers": ["https://provider.invalid"],
                },
            )
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://provider.invalid",
                    "authorization_endpoint": "https://provider.invalid/authorize",
                    "token_endpoint": "https://provider.invalid/token",
                    "device_authorization_endpoint": "https://provider.invalid/device",
                    "registration_endpoint": "https://provider.invalid/register",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if request.url.path == "/register":
            return httpx.Response(201, json={"client_id": "sevn-fixture"})
        if request.url.path == "/device":
            return httpx.Response(
                200,
                json={
                    "device_code": device_code,
                    "user_code": "TEST-CODE",
                    "verification_uri": "https://provider.invalid/verify",
                    "expires_in": 120,
                    "interval": 1,
                },
            )
        assert request.url.path == "/token"
        exchanges.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": access,
                "refresh_token": refresh,
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    monkeypatch.setattr(
        registry,
        "oauth_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(serve)),
    )
    return access, refresh, exchanges, device_code


async def test_oauth_complete_stores_token_refs_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.secrets.backends import open_backend

    access, refresh, exchanges, _ = _oauth_provider(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_, client):
        server_id = await _oauth_server(client)
        with canary() as probe:
            started = await _rpc(
                client, "mcp.oauth_start", server_id=server_id, op_id=mint_id("op_")
            )
            query = parse_qs(urlsplit(started["authorization_url"]).query)
            assert query["code_challenge_method"] == ["S256"]
            assert query["state"] == [started["state"]]
            await _rpc(
                client,
                "mcp.oauth_complete",
                state=started["state"],
                code="fixture-code",
                op_id=mint_id("op_"),
            )
            assert exchanges[0]["code"] == ["fixture-code"]
            assert exchanges[0]["code_verifier"]
            refs = json.loads(
                fetch_all(
                    tmp_path, "SELECT oauth_refs FROM mcp_servers WHERE id = ?", (server_id,)
                )[0]["oauth_refs"]
            )
            backend = open_backend(Settings.load(), Paths.from_env())
            for key, value in (("access_token", access), ("refresh_token", refresh)):
                assert refs[key].startswith("secret://")
                assert backend.get(refs[key].removeprefix("secret://")) == value
                probe.assert_absent(value)


async def test_oauth_complete_rejects_unknown_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.api.mcp")
    async with connected(tmp_path, monkeypatch) as (_, client):
        response, _ = await request(
            client,
            "mcp.oauth_complete",
            {"state": "not-issued", "code": "fixture", "op_id": mint_id("op_")},
        )
        assert error_body(response)["code"] == "invalid_oauth_state"


async def test_oauth_state_is_single_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, exchanges, _ = _oauth_provider(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_, client):
        server_id = await _oauth_server(client)
        started = await _rpc(client, "mcp.oauth_start", server_id=server_id, op_id=mint_id("op_"))
        params = {"state": started["state"], "code": "fixture"}
        await _rpc(client, "mcp.oauth_complete", **params, op_id=mint_id("op_"))
        response, _ = await request(
            client, "mcp.oauth_complete", {**params, "op_id": mint_id("op_")}
        )
        assert error_body(response)["code"] == "invalid_oauth_state"
        assert len(exchanges) == 1


async def test_oauth_start_uses_the_client_callback_for_a_remote_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    _oauth_provider(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (host, client):
        server_id = await _oauth_server(client)
        remote = Session.for_test(scope="owner", loopback=False, hub=host.hub)
        redirect = "https://spa.example.test/oauth/callback"
        response = await dispatch(
            remote,
            Req(
                t="req",
                id="w1-remote",
                m="mcp.oauth_start",
                p={
                    "server_id": server_id,
                    "redirect_uri": redirect,
                    "op_id": mint_id("op_"),
                },
            ),
        )
        assert response.e is None
        assert response.r is not None
        query = parse_qs(urlsplit(str(response.r["authorization_url"])).query)
        assert query["redirect_uri"] == [redirect]


async def test_oauth_device_code_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from support.chat import poll_rows

    _, _, exchanges, device_code = _oauth_provider(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_, client):
        server_id = await _oauth_server(client)
        started = await _rpc(
            client,
            "mcp.oauth_start",
            server_id=server_id,
            grant="device_code",
            op_id=mint_id("op_"),
        )
        assert started["user_code"] == "TEST-CODE"
        assert started["verification_uri"] == "https://provider.invalid/verify"
        assert device_code not in json.dumps(started)
        await poll_rows(
            tmp_path,
            "SELECT oauth_refs FROM mcp_servers WHERE id = ?",
            (server_id,),
            lambda rows: bool(rows and rows[0]["oauth_refs"]),
        )
        assert exchanges[0]["device_code"] == [device_code]
