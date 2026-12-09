"""Peer-to-peer lane history, draft and restoration contracts for the app shell."""

from pathlib import Path

import pytest
from support.chat import connected, error_body, mint_id, ok, request

pytestmark = pytest.mark.xfail(strict=False, reason="green after W4")


async def test_create_from_message_drafts_without_creating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.http  # noqa: F401

    async with connected(tmp_path, monkeypatch) as (_, client):
        draft, _ = await request(
            client,
            "bots.create_from_message",
            {"text": "Track quarterly budgets", "op_id": mint_id("op_")},
        )
        result = ok(draft)
        assert result["name"] and result["instructions"] and result["main_job"]
        listed, _ = await request(client, "bots.list", {})
        assert ok(listed)["bots"] == []


@pytest.mark.parametrize("running", [True, False])
async def test_reassign_links_history_and_rejects_busy_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    import sevn.http  # noqa: F401
    from sevn.domain.agents import AgentService

    async with connected(tmp_path, monkeypatch) as (_, client):
        source, _ = await request(
            client, "bots.create", {"name": "Source", "op_id": mint_id("op_")}
        )
        target, _ = await request(
            client, "bots.create", {"name": "Target", "op_id": mint_id("op_")}
        )
        lane = await AgentService().spawn(str(ok(source)["id"]))
        if running:
            await AgentService().set_status(lane.id, "running")
        moved, _ = await request(
            client,
            "agents.reassign",
            {
                "agent_id": lane.id,
                "to_bot_id": ok(target)["id"],
                "note": "continue research",
                "op_id": mint_id("op_"),
            },
        )
        if running:
            assert error_body(moved)["code"] == "busy"
        else:
            assert ok(moved)
            old, _ = await request(client, "agents.get", {"agent_id": lane.id})
            prior = ok(old)
            assert prior["status"] == "archived"
            replacement, _ = await request(
                client, "agents.get", {"agent_id": prior["reassigned_to"]}
            )
            assert ok(replacement)["bot_id"] == ok(target)["id"]
            restored, _ = await request(
                client, "agents.restore", {"agent_id": lane.id, "op_id": mint_id("op_")}
            )
            assert ok(restored)["read_only"] is True


async def test_avatar_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    import sevn.http  # noqa:F401

    avatar = "data:image/png;base64," + base64.b64encode(b"a" * (256 * 1024 + 1)).decode("ascii")
    async with connected(tmp_path, monkeypatch) as (_, client):
        result, _ = await request(
            client, "bots.create", {"name": "Too large", "avatar": avatar, "op_id": mint_id("op_")}
        )
        assert error_body(result)["code"] == "invalid_params"
        listed, _ = await request(client, "bots.list", {})
        assert ok(listed)["bots"] == []


async def test_restore_when_parallel_cap_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.http  # noqa:F401
    from sevn.domain.agents import AgentService

    monkeypatch.setenv("SEVN_BOTS__MAX_PARALLEL_AGENTS", "1")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Single lane", "op_id": mint_id("op_")}
        )
        bot = str(ok(created)["id"])
        agents = AgentService()
        running = await agents.spawn(bot)
        archived = await agents.spawn(bot)
        await agents.set_status(running.id, "running")
        await agents.set_status(archived.id, "archived")
        result, _ = await request(
            client, "agents.restore", {"agent_id": archived.id, "op_id": mint_id("op_")}
        )
        assert error_body(result)["code"] == "busy"
        assert (await agents.get(archived.id)).status == "archived"
