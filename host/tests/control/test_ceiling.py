"""A per-bot grant never exceeds the owner's current host ceiling."""

import pytest
from support.memory import memory_host
from support.pairing import call, op_id, owner_client

pytestmark = pytest.mark.xfail(reason="green after W3", strict=False)


async def test_full_bot_refused_on_restricted(tmp_path, monkeypatch):
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="restricted"\n'
    ) as host:
        reply = await call(
            await owner_client(host),
            "bots.create",
            {"name": "Atlas", "access": "full", "op_id": op_id()},
        )
        assert reply["e"]["code"] == "over_ceiling"
        assert "restricted" in reply["e"]["message"]


async def test_grant_must_belong_to_current_extra_roots(tmp_path, monkeypatch):
    home = tmp_path / "host"
    home.mkdir()
    monkeypatch.setenv("SEVN_WORKSPACES", str(home / "workspaces"))
    shared = tmp_path / "allowed"
    shared.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    async with memory_host(home, monkeypatch) as host:
        client = await owner_client(host)
        bot = (await call(client, "bots.create", {"name": "Atlas", "op_id": op_id()}))["r"]
        assert "e" not in await call(
            client, "control.set", {"patch": {"fs_extra_roots": [str(shared)]}, "op_id": op_id()}
        )
        grant = {"bot_id": bot["id"], "mode": "ro"}
        rejected = await call(
            client, "bots.fs_grant", {**grant, "path": str(outside), "op_id": op_id()}
        )
        assert rejected["e"]["code"] == "over_ceiling" and rejected["e"]["message"]
        assert "e" not in await call(
            client, "bots.fs_grant", {**grant, "path": str(shared), "op_id": op_id()}
        )
        from sevn.control.grants import active_grants

        assert [(str(row.path), row.mode) for row in await active_grants(bot["id"])] == [
            (str(shared), "ro")
        ]
        assert "e" not in await call(
            client, "control.set", {"patch": {"fs_extra_roots": []}, "op_id": op_id()}
        )
        assert not await active_grants(bot["id"])
