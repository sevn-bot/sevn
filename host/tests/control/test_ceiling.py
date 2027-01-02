"""A per-bot grant never exceeds the owner's current host ceiling."""

from support.memory import memory_host
from support.pairing import call, op_id, owner_client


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


async def test_existing_full_bot_runs_as_workspace_after_lowering(tmp_path, monkeypatch):
    from sevn.domain.agents import AgentService
    from sevn.tools import shell

    async def record(argv, cwd, env):
        assert argv[0] == "workspace-sandbox"
        return shell.ProcessResult(
            returncode=0, stdout="", stderr="", timed_out=False, truncated=False
        )

    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setattr(shell, "workspace_argv", lambda *args, **kwargs: ["workspace-sandbox"])
    monkeypatch.setattr(shell, "run_process", record)
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        reply = await call(
            client, "bots.create", {"name": "Atlas", "access": "full", "op_id": op_id()}
        )
        bot = reply["r"]
        agent = await AgentService().spawn(bot["id"])
        assert "e" not in await call(
            client, "control.set", {"patch": {"level": "restricted"}, "op_id": op_id()}
        )
        refused = await call(
            client, "bots.update", {"bot_id": bot["id"], "access": "full", "op_id": op_id()}
        )
        assert refused["e"]["code"] == "over_ceiling"
        assert "e" not in await call(
            client,
            "host.set_sandbox_mode",
            {"mode": "allow_all", "confirm": "I understand", "op_id": op_id()},
        )
        result = await shell.execute(bot["id"], agent.id, "true")
        assert result.returncode == 0


async def test_revocation_removes_grant_and_records_audit(tmp_path, monkeypatch):
    from sevn.control.grants import active_grants

    home = tmp_path / "host"
    root = tmp_path / "shared"
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv("SEVN_WORKSPACES", str(home / "workspaces"))
    async with memory_host(
        home, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        bot = (await call(client, "bots.create", {"name": "Atlas", "op_id": op_id()}))["r"]
        assert "e" not in await call(
            client, "control.set", {"patch": {"fs_extra_roots": [str(root)]}, "op_id": op_id()}
        )
        entry = {"bot_id": bot["id"], "path": str(root)}
        assert "e" not in await call(
            client, "bots.fs_grant", {**entry, "mode": "rw", "op_id": op_id()}
        )
        assert (await call(client, "bots.fs_list", {"bot_id": bot["id"]}))["r"]["grants"]
        root.rename(tmp_path / "moved")
        root.mkdir()
        assert await active_grants(bot["id"]) == []
        assert "e" not in await call(client, "bots.fs_revoke", {**entry, "op_id": op_id()})
        assert await active_grants(bot["id"]) == []
        actions = (await call(client, "audit.list", {}))["r"]["rows"]
        assert [row["action"] for row in actions if row["bot_id"] == bot["id"]] == [
            "bots.fs_grant",
            "bots.fs_revoke",
        ]
