from __future__ import annotations

import secrets

import pytest
from sevn.contracts.frames import Req
from sevn.protocol.registry import dispatch
from sevn.protocol.session import Session
from support.chat import connected, error_body, fetch_all, mint_id, ok, poll_rows, request
from support.genui import (
    assert_absent,
    caps_session,
    pending_secret,
    scripted_turn,
    secret_call,
    start_turn,
    submit,
    wait_for_event,
)


async def test_request_creates_secretfield_surface_and_waits(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as (host, client):
        observer = await caps_session(host, [])
        with scripted_turn(secret_call()):
            await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            frame = await wait_for_event(observer, "ui.surface")
            [row] = await poll_rows(
                tmp_path,
                "SELECT status FROM turns "
                "WHERE id=(SELECT turn_id FROM secret_requests WHERE id=?)",
                (request_id,),
                lambda rows: bool(rows) and rows[0]["status"] == "waiting",
            )
            assert row["status"] == "waiting"
            assert all(text in str(frame["d"]) for text in ("SecretField", request_id, "Demo key"))


async def test_submit_stores_and_returns_handle_only(tmp_path, monkeypatch):
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.secrets.backends import open_backend

    secret = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call()) as results:
            _, job_id = await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            op_id = mint_id("op_")
            reply = ok(await submit(client, request_id, secret, op_id=op_id))
            replay = ok(await submit(client, request_id, secret, op_id=op_id))
            assert reply == replay
            assert reply["request_id"] == request_id
            assert reply["name"] == "demo-key"
            assert reply["status"] == "saved"
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
        [ref] = fetch_all(tmp_path, "SELECT store_key FROM secret_refs WHERE name=?", ("demo-key",))
        backend = open_backend(Settings.load(), Paths.from_env())
        assert backend.get(ref["store_key"]) == secret
        assert results[-1].content == {"secret": "secret://host/demo-key", "status": "saved"}
        assert_absent(secret, reply, replay, results)


async def test_submit_requires_owner_scope(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as (host, _):
        params = {
            "request_id": mint_id("sr_"),
            "value": secrets.token_urlsafe(24),
            "op_id": mint_id("op_"),
        }
        session = Session.for_test(scope="member", hub=host.hub)
        reply = await dispatch(session, Req(t="req", id="request", m="secret.submit", p=params))
        assert reply.e is not None
        assert reply.e.code == "forbidden"
        assert reply.e.message == "forbidden"
        assert_absent(params["value"], reply)


async def test_submit_rate_limit(tmp_path, monkeypatch):
    secret = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (_, client):
        replies = [await submit(client, mint_id("sr_"), secret) for _ in range(11)]
        first = error_body(replies[0])
        last = error_body(replies[-1])
        assert first["code"] == "not_found"
        assert "request" in first["message"].lower()
        assert last["code"] == "rate_limited"
        assert last["message"]
        assert_absent(secret, replies)


async def test_otp_not_stored(tmp_path, monkeypatch):
    secret = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call(kind="otp")) as results:
            _, job_id = await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            reply = ok(await submit(client, request_id, secret))
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
        assert results[-1].content == {"secret": f"otp://{request_id}", "status": "saved"}
        assert not fetch_all(tmp_path, "SELECT name FROM secret_refs WHERE name=?", ("demo-key",))
        rows = [tuple(row) for row in fetch_all(tmp_path, "SELECT * FROM secret_requests")]
        assert_absent(secret, reply, results, rows, (tmp_path / "sevn.db").read_bytes())


async def test_scope_agent_deleted_when_agent_done(tmp_path, monkeypatch):
    from sevn.domain.agents import AgentService

    secret = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call(scope="agent")):
            _, job_id = await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            reply = ok(await submit(client, request_id, secret))
            [row] = await poll_rows(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
        assert fetch_all(tmp_path, "SELECT name FROM secret_refs WHERE name=?", ("demo-key",))
        await AgentService().set_status(row["agent_id"], "done")
        assert not fetch_all(tmp_path, "SELECT name FROM secret_refs WHERE name=?", ("demo-key",))
        assert_absent(secret, reply)


@pytest.mark.parametrize("purge", [False, True])
@pytest.mark.parametrize("scope", ["bot", "agent"])
async def test_deleting_a_bot_deletes_its_secrets(tmp_path, monkeypatch, scope, purge):
    from sevn.secrets.errors import SecretNotFound
    from sevn.secrets.refs import backend

    secret, shared = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        for owner_scope, value in (("host", shared), (scope, secret)):
            with scripted_turn(secret_call(scope=owner_scope)):
                bot_id, job_id = await start_turn(host, client)
                ok(await submit(client, await pending_secret(tmp_path), value))
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id=?",
                    (job_id,),
                    lambda rows: rows[0]["status"] == "done",
                )
        rows = fetch_all(tmp_path, "SELECT scope, store_key FROM secret_refs")
        keys = {row["scope"]: row["store_key"] for row in rows}
        assert backend().get(keys[scope]) == secret
        reply = (
            await request(
                client,
                "bots.delete",
                {"bot_id": bot_id, "purge": purge, "op_id": mint_id("op_")},
            )
        )[0]
        ok(reply)
        left = fetch_all(tmp_path, "SELECT scope FROM secret_refs")
        assert [row["scope"] for row in left] == ["host"]
        with pytest.raises(SecretNotFound):
            backend().get(keys[scope])
        assert backend().get(keys["host"]) == shared
        assert_absent(secret, reply)


@pytest.mark.parametrize("end", ["delete", "done"])
async def test_a_rotation_prompt_ends_with_its_agent(tmp_path, monkeypatch, end):
    """Answering it later must not store a secret for an agent that is over."""
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call(scope="agent")):
            bot_id, job_id = await start_turn(host, client)
            ok(await submit(client, await pending_secret(tmp_path), secrets.token_urlsafe(24)))
            [job] = await poll_rows(
                tmp_path,
                "SELECT agent_id, status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
        agent_id = job["agent_id"]
        params = {"name": "demo-key", "scope": "agent", "owner_id": agent_id}
        frame, _ = await request(client, "secrets.rotate", {**params, "op_id": mint_id("op_")})
        rotation = ok(frame)["request_id"]
        if end == "done":
            await AgentService().set_status(agent_id, "done")
        else:
            params = {"bot_id": bot_id, "purge": False, "op_id": mint_id("op_")}
            ok((await request(client, "bots.delete", params))[0])
        late = await submit(client, rotation, secrets.token_urlsafe(24))
        assert error_body(late) == {"code": "not_found", "message": "secret request not found"}
        assert not fetch_all(tmp_path, "SELECT name FROM secret_refs")


async def test_a_bot_stays_when_its_secrets_cannot_be_deleted(tmp_path, monkeypatch):
    from sevn.secrets import refs
    from sevn.secrets.errors import SecretsLocked

    def locked():
        raise SecretsLocked

    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call(scope="bot")):
            bot_id, _job_id = await start_turn(host, client)
            ok(await submit(client, await pending_secret(tmp_path), secrets.token_urlsafe(24)))
        monkeypatch.setattr(refs, "backend", locked)
        reply = (
            await request(
                client, "bots.delete", {"bot_id": bot_id, "purge": True, "op_id": mint_id("op_")}
            )
        )[0]
        assert reply["e"]["code"] == "secrets_locked"
        assert "locked" in reply["e"]["message"]
        assert fetch_all(tmp_path, "SELECT id FROM bots WHERE id=?", (bot_id,))
        assert fetch_all(tmp_path, "SELECT name FROM secret_refs WHERE owner_id=?", (bot_id,))


async def test_secrets_list_never_has_values(tmp_path, monkeypatch):
    secret = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with scripted_turn(secret_call()):
            await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            submitted = ok(await submit(client, request_id, secret))
            reply = ok((await request(client, "secrets.list", {}))[0])
        [metadata] = [item for item in reply["secrets"] if item["name"] == "demo-key"]
        assert metadata["scope"] == "host"
        assert metadata["kind"] == "api_key"
        assert "value" not in metadata
        assert_absent(secret, submitted, reply)


@pytest.mark.parametrize("runtime_name", ["claude", "codex", "opencode"])
async def test_secret_request_available_to_cli_via_bridge(tmp_path, monkeypatch, runtime_name):
    import asyncio

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.tools.registry import TurnDeps
    from support.chat import insert_job, insert_turn
    from support.genui import mcp_tools

    value = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await BotService().create("Bridge secret fixture", runtime=runtime_name)
        agent = await AgentService().spawn(bot.id)
        job_id = await insert_job(
            tmp_path,
            bot_id=bot.id,
            agent_id=agent.id,
            text="Fixture secret request",
            status="started",
        )
        turn_id = await insert_turn(
            tmp_path, agent_id=agent.id, thread_id=agent.thread_id, job_id=job_id, status="running"
        )
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn_id)
        async with mcp_tools(deps) as mcp:
            assert "secret.request" in {tool.name for tool in (await mcp.list_tools()).tools}
            pending_call = asyncio.create_task(mcp.call_tool(*secret_call()))
            try:
                request_id = await pending_secret(tmp_path)
                receipt = ok(await submit(client, request_id, value))
                result = await asyncio.wait_for(pending_call, timeout=5)
            finally:
                if not pending_call.done():
                    pending_call.cancel()
                    await asyncio.gather(pending_call, return_exceptions=True)
            assert not result.is_error
            assert "secret://host/demo-key" in result.model_dump_json()
            assert_absent(value, receipt, result)
