"""System tool requests use named managers and owner-defined policy floors."""

import pytest


@pytest.mark.parametrize("packages", [[], ["-r"], ["a;b"], ["../outside"], ["a b"], ["p"] * 21])
def test_invalid_packages_never_start_a_manager(packages):
    from sevn.domain.errors import DomainError
    from sevn.tools.system import package_command

    with pytest.raises(DomainError, match="package") as error:
        package_command("apt", packages)
    assert error.value.code == "invalid_params"


@pytest.mark.parametrize(
    ("manager", "flag"),
    [
        ("brew", "install"),
        ("pip", "--user"),
        ("uv", "tool"),
        ("npm", "--prefix"),
        ("flatpak", "--user"),
        ("cargo", "install"),
    ],
)
def test_user_package_command(manager, flag):
    from sevn.tools.system import package_command

    argv = package_command(manager, ["example"])
    assert argv[0] == manager and flag in argv and argv[-1] == "example"
    assert "sudo" not in argv


@pytest.mark.parametrize(
    ("level", "field", "risk", "policy", "expected"),
    [
        ("full", "never", "high", "auto", "deny"),
        ("standard", "ask", "medium", "auto", "ask"),
        ("full", "allow", "high", "ask", "ask"),
    ],
)
def test_action_floor(level, field, risk, policy, expected):
    from sevn.control.profile import action_decision

    assert action_decision(level=level, permission=field, risk=risk, bot_policy=policy) == expected


@pytest.mark.parametrize(("platform", "manager"), [("darwin", "launchctl"), ("linux", "systemctl")])
def test_user_service_targets_only_the_user_manager(platform, manager):
    from sevn.tools.system import service_command

    argv = service_command(
        platform=platform, action="restart", name="example.service", system=False
    )
    assert argv[0] == manager
    assert any(arg == "--user" or arg.startswith("gui/") for arg in argv)


@pytest.mark.parametrize("permission", ["ask", "allow"])
async def test_named_mutation_rechecks_owner_approval_and_audits_exit(
    tmp_path, monkeypatch, permission
):
    from sevn.domain.errors import DomainError
    from sevn.tools import system
    from sevn.tools.registry import TurnDeps
    from sevn.tools.shell import ProcessResult
    from support.memory import memory_host
    from support.pairing import call, op_id, owner_client

    seen = []

    async def fake_run(argv, cwd, env):
        seen.append((argv, cwd, env))
        return ProcessResult(returncode=7, stdout="", stderr="", timed_out=False, truncated=False)

    monkeypatch.setattr(system, "_run", fake_run)
    monkeypatch.setattr(system, "_manager", lambda name, path: f"/trusted/bin/{name}")
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra=f'\n[host.control]\nlevel="standard"\npackages="{permission}"\n',
    ) as host:
        client = await owner_client(host)
        reply = await call(
            client, "bots.create", {"name": "Atlas", "approval_policy": "auto", "op_id": op_id()}
        )
        deps = TurnDeps(bot_id=reply["r"]["id"])
        with pytest.raises(system.ApprovalRequired):
            await system.install(deps, "pip", ["example"], approved=False)
        assert not seen

        output = await system.install(deps, "pip", ["example"], approved=True)
        assert "exit code: 7" in output
        argv, _, env = seen.pop()
        assert argv[0] == "/trusted/bin/pip" and "--user" in argv and argv[-1] == "example"
        assert not any(key.startswith(("SUDO_", "SEVN_", "DOCKER_")) for key in env)
        rows = (await call(client, "audit.list", {}))["r"]["rows"]
        assert rows[-1]["detail"]["exit_code"] == "7"
        assert rows[-1]["detail"]["approval"] == "approved"

        assert "e" not in await call(
            client, "control.set", {"patch": {"packages": "never"}, "op_id": op_id()}
        )
        with pytest.raises(DomainError, match="packages") as denied:
            await system.install(deps, "pip", ["example"], approved=True)
        assert denied.value.code == "over_ceiling"
        assert not seen


async def test_system_manager_is_disabled_without_sudo(tmp_path, monkeypatch):
    from sevn.domain.errors import DomainError
    from sevn.tools import system
    from sevn.tools.registry import TurnDeps
    from support.memory import memory_host
    from support.pairing import call, op_id, owner_client

    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        reply = await call(client, "bots.create", {"name": "Atlas", "op_id": op_id()})
        with pytest.raises(DomainError, match=r"host\.control\.sudo") as denied:
            await system.install(
                TurnDeps(bot_id=reply["r"]["id"]), "apt", ["example"], approved=True
            )
        assert denied.value.code == "sudo_disabled"


async def test_named_tool_waits_for_owner_and_keeps_manager_output_local(tmp_path, monkeypatch):
    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind
    from sevn.tools import system
    from sevn.tools.shell import ProcessResult
    from support.canary import canary
    from support.chat import connected, fetch_all, load_modules, mint_id, ok, poll_rows, request

    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending", "sevn.api.control")
    async with connected(tmp_path, monkeypatch) as (host, client):
        with canary() as capture:
            starts = []

            async def fake_run(argv, cwd, env):
                starts.append(argv)
                assert capture.value not in str(env)
                return ProcessResult(
                    returncode=0,
                    stdout=capture.value,
                    stderr=capture.value,
                    timed_out=False,
                    truncated=False,
                )

            monkeypatch.setattr(system, "_run", fake_run)
            monkeypatch.setattr(system, "_manager", lambda name, path: f"/trusted/bin/{name}")
            use_model(
                function_model(
                    [
                        [
                            {
                                "kind": "tool",
                                "name": "system.install",
                                "args": {"manager": "pip", "packages": ["example"]},
                            }
                        ],
                        [{"kind": "text", "text": "Done."}],
                    ]
                )
            )
            bind(host.hub)
            bot = ok(
                (
                    await request(
                        client,
                        "bots.create",
                        {"name": "Nimbus", "approval_policy": "allow_all", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot["id"], "text": "install example", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            rows = await poll_rows(
                tmp_path,
                "SELECT id, payload FROM pending_requests WHERE status = 'waiting'",
                (),
                bool,
            )
            assert "system.install" in rows[0]["payload"]
            assert starts == []
            ok(
                (
                    await request(
                        client,
                        "pending.answer",
                        {"pending_id": rows[0]["id"], "answer": "approve", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            await poll_rows(
                tmp_path,
                "SELECT status FROM turns",
                (),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
            assert len(starts) == 1
            assert capture.value not in str(fetch_all(tmp_path, "SELECT detail FROM audit_log"))
            capture.assert_absent(capture.value)


async def test_profile_narrowing_cancels_running_named_action(tmp_path, monkeypatch):
    import asyncio

    from sevn.tools import system
    from sevn.tools.registry import TurnDeps
    from support.memory import memory_host
    from support.pairing import call, op_id, owner_client

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_run(argv, cwd, env):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(system, "_run", fake_run)
    monkeypatch.setattr(system, "_manager", lambda name, path: f"/trusted/bin/{name}")
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        reply = await call(client, "bots.create", {"name": "Atlas", "op_id": op_id()})
        deps = TurnDeps(bot_id=reply["r"]["id"])
        async with asyncio.TaskGroup() as group:
            install = group.create_task(system.install(deps, "pip", ["example"], approved=True))
            await asyncio.wait_for(started.wait(), timeout=3)
            assert "e" not in await call(
                client, "control.set", {"patch": {"packages": "never"}, "op_id": op_id()}
            )
            assert cancelled.is_set()
        assert "host profile stopped" in install.result()


async def test_package_process_passes_an_argument_vector_to_the_sandbox(tmp_path, monkeypatch):
    from sevn.tools import system
    from sevn.tools.shell import ProcessResult

    argv = ["/trusted/bin/pip", "install", "--user", "example"]

    def sandbox(command, *, root, network, include_shared):
        assert command == argv
        assert root == tmp_path
        assert network is True and include_shared is False
        return ["workspace-sandbox", *command]

    async def process(command, cwd, env):
        assert command == ["workspace-sandbox", *argv]
        assert cwd == tmp_path
        return ProcessResult(returncode=0, stdout="", stderr="", timed_out=False, truncated=False)

    monkeypatch.setattr(system, "workspace_argv", sandbox)
    monkeypatch.setattr(system, "run_process", process)
    assert (await system._run(argv, tmp_path, {})).returncode == 0


async def test_user_service_launches_only_the_named_user_unit(tmp_path, monkeypatch):
    from sevn.tools import system
    from sevn.tools.registry import TurnDeps
    from sevn.tools.shell import ProcessResult
    from support.memory import memory_host
    from support.pairing import call, op_id, owner_client

    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setattr(system, "_manager", lambda name, path: f"/trusted/bin/{name}")

    async def process(argv, cwd, env):
        assert argv == [
            "/trusted/bin/systemctl",
            "--user",
            "--no-pager",
            "restart",
            "fixture.service",
        ]
        assert env["XDG_RUNTIME_DIR"].startswith("/run/user/")
        return ProcessResult(returncode=0, stdout="", stderr="", timed_out=False, truncated=False)

    monkeypatch.setattr(system, "run_process", process)
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        reply = await call(client, "bots.create", {"name": "Atlas", "op_id": op_id()})
        argv = system.service_command(
            platform="linux", action="restart", name="fixture.service", system=False
        )
        result = await system._dispatch(
            TurnDeps(bot_id=reply["r"]["id"]),
            argv,
            field="services",
            privileged=False,
            approved=True,
        )
        assert "exit code: 0" in result
