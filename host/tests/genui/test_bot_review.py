"""Owner edits, retry handling and protection of host-authored review cards."""

import json
from contextlib import asynccontextmanager

import pytest
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotService
from sevn.tools.bot_profiles import BotProposal, ProposedCreation, create_bot
from sevn.tools.registry import TurnDeps
from support.chat import (
    connected,
    error_body,
    fetch_all,
    insert_job,
    insert_turn,
    mint_id,
    ok,
    request,
)


@asynccontextmanager
async def review(home, monkeypatch):
    from support.chat import load_modules

    load_modules("sevn.api.pending")
    async with connected(home, monkeypatch) as (_, client):
        bot = await BotService().create("Creator", approval_policy="ask")
        agent = await AgentService().spawn(bot.id)
        job = await insert_job(home, bot_id=bot.id, agent_id=agent.id, text="create a bot")
        turn = await insert_turn(
            home, agent_id=agent.id, thread_id=agent.thread_id, job_id=job, status="running"
        )
        deps = TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn)
        proposal = await create_bot(deps, BotProposal(name="Draft", instructions="Review reports"))
        assert isinstance(proposal, ProposedCreation)
        [surface] = fetch_all(
            home, "SELECT id, state FROM ui_surfaces WHERE agent_id=?", (agent.id,)
        )
        card = json.loads(surface["state"])[1]["updateComponents"]["components"][0]
        assert card["component"] == "sevn.ApprovalCard"
        assert card["profile"]["name"] == "Draft"
        yield client, proposal.pending_id, surface["id"], deps


async def test_edit_approve_and_replay(tmp_path, monkeypatch):
    async with review(tmp_path, monkeypatch) as (client, pending_id, surface, deps):
        params = {
            "surface_id": surface,
            "action": "approve",
            "data": {"name": "Reviewed", "scope": "Operations", "skills": ["pdf"]},
            "op_id": mint_id("op_"),
        }
        result = ok((await request(client, "ui.action", params))[0])
        assert result["job_id"] is None
        assert ok((await request(client, "ui.action", params))[0]) == result
        [child] = fetch_all(
            tmp_path,
            "SELECT id,name,scope,instructions FROM bots WHERE created_by=?",
            (deps.bot_id,),
        )
        assert tuple(child)[1:] == ("Reviewed", "Operations", "Review reports")
        [skill] = fetch_all(
            tmp_path, "SELECT name,enabled FROM bot_skills WHERE bot_id=?", (child["id"],)
        )
        assert tuple(skill) == ("pdf", 1)
        [pending] = fetch_all(
            tmp_path, "SELECT status,answer FROM pending_requests WHERE id=?", (pending_id,)
        )
        assert (
            pending["status"] == "resolved"
            and json.loads(pending["answer"])["bot_id"] == child["id"]
        )
        late = await request(client, "ui.action", params | {"op_id": mint_id("op_")})
        assert error_body(late[0])["code"] == "pending_resolved"
        assert not fetch_all(tmp_path, "SELECT id FROM jobs WHERE origin='ui'")


@pytest.mark.parametrize(
    "data",
    [{"access": "full"}, {"skills": ["unavailable-skill"]}, {"runtime": "unregistered-binary"}],
)
async def test_invalid_edits_leave_proposal_open(tmp_path, monkeypatch, data):
    async with review(tmp_path, monkeypatch) as (client, pending, surface, _deps):
        attempted = await request(
            client,
            "ui.action",
            {"surface_id": surface, "action": "approve", "data": data, "op_id": mint_id("op_")},
        )
        code = "not_found" if "skills" in data else "invalid_params"
        assert error_body(attempted[0])["code"] == code
        [row] = fetch_all(tmp_path, "SELECT status FROM pending_requests WHERE id=?", (pending,))
        assert row["status"] == "waiting"


@pytest.mark.parametrize("use_card", [True, False])
async def test_deny_closes_surface_without_creating_a_bot(tmp_path, monkeypatch, use_card):
    async with review(tmp_path, monkeypatch) as (client, pending, surface, deps):
        from sevn.genui.errors import SurfaceError
        from sevn.genui.surfaces import render_surface

        with pytest.raises(SurfaceError, match="reserved") as denied:
            await render_surface(
                surface_id=surface,
                agent_id=deps.agent_id,
                turn_id=deps.turn_id,
                messages=[{"version": "v0.9", "deleteSurface": {"surfaceId": surface}}],
                hub=None,
            )
        assert denied.value.code == "forbidden"
        if use_card:
            ok(
                (
                    await request(
                        client,
                        "ui.action",
                        {
                            "surface_id": surface,
                            "action": "deny",
                            "data": {},
                            "op_id": mint_id("op_"),
                        },
                    )
                )[0]
            )
        else:
            ok(
                (
                    await request(
                        client,
                        "pending.answer",
                        {"pending_id": pending, "answer": "deny", "op_id": mint_id("op_")},
                    )
                )[0]
            )
        [row] = fetch_all(tmp_path, "SELECT state FROM ui_surfaces WHERE id=?", (surface,))
        assert "deleteSurface" in json.loads(row["state"])[-1]
        assert not fetch_all(tmp_path, "SELECT id FROM bots WHERE created_by=?", (deps.bot_id,))
