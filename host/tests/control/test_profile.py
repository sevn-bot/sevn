"""The owner-visible host profile and its persistent audit trail (plan 0035)."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from support.chat import fetch_all
from support.memory import memory_host
from support.migrations import down_revision_of, revision_ending, script_head
from support.pairing import call, op_id, owner_client, register_methods


@pytest.mark.parametrize(
    ("level", "packages", "sudo"),
    [("restricted", "never", "never"), ("standard", "ask", "never"), ("full", "ask", "ask")],
)
async def test_profile_defaults(tmp_path, monkeypatch, level, packages, sudo):
    async with memory_host(
        tmp_path, monkeypatch, config_extra=f'\n[host.control]\nlevel="{level}"\n'
    ) as host:
        response = await call(await owner_client(host), "control.get", {})
        profile = response["r"]["profile"]
        assert profile["level"] == level
        assert profile["packages"] == profile["services"] == packages
        assert profile["sudo"] == sudo
        assert profile["docker_socket"] is False
        assert response["r"]["sources"]["level"] == "config"


@pytest.mark.parametrize(
    ("container", "kind", "want"),
    [(True, "", "full"), (False, "vm", "full"), (False, "", "standard")],
)
def test_platform_default(container, kind, want, monkeypatch):
    from sevn.control.defaults import default_level

    monkeypatch.setenv("SEVN_HOST_KIND", kind)
    assert default_level(container=container) == want


@pytest.mark.parametrize("scope", ["member", "read_only"])
async def test_control_set_requires_owner_or_effective_owner(tmp_path, monkeypatch, scope):
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    register_methods()
    async with memory_host(tmp_path, monkeypatch) as host:
        ctx = Session.for_test(scope=scope, hub=host.hub)
        response = await dispatch(
            ctx,
            Req(
                t="req",
                id="ctl",
                m="control.set",
                p={"patch": {"level": "restricted"}, "op_id": op_id()},
            ),
        )
        if scope == "read_only":
            assert response.e is not None and response.e.code == "forbidden" and response.e.message
        else:
            assert response.e is None


async def test_remote_widening_needs_confirmation_code(tmp_path, monkeypatch):
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="restricted"\n'
    ) as host:
        register_methods()
        remote = Session.for_test(
            scope="owner", loopback=False, hub=host.hub, device_id="test-device"
        )
        req = Req(
            t="req", id="widen", m="control.set", p={"patch": {"level": "full"}, "op_id": op_id()}
        )
        res = await dispatch(remote, req)
        assert res.e is not None and res.e.code == "confirm_required" and res.e.message
        profile = await call(await owner_client(host), "control.get", {})
        assert profile["r"]["profile"]["level"] == "restricted"


async def test_local_confirmation_is_bound_and_single_use(tmp_path, monkeypatch):
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="restricted"\n'
    ) as host:
        client = await owner_client(host)

        async def remote_call(device, method, params):
            remote = Session.for_test(scope="owner", loopback=False, hub=host.hub, device_id=device)
            return await dispatch(
                remote, Req(t="req", id=op_id(), m=method, p={**params, "op_id": op_id()})
            )

        patch = {"level": "full"}
        issued = await remote_call("original", "control.set", {"patch": patch})
        assert issued.e is not None and issued.e.code == "confirm_required"
        code = issued.e.data["code"]
        confirmed = await remote_call("original", "control.confirm", {"code": code})
        assert confirmed.e is not None and confirmed.e.code == "forbidden"
        denied = await remote_call(
            "original", "control.set", {"patch": patch, "confirmation": code}
        )
        assert denied.e is not None and denied.e.code == "confirm_required"
        assert (await call(client, "control.confirm", {"code": code, "op_id": op_id()}))["r"] == {
            "confirmed": True
        }
        for device, attempted in [
            ("different", patch),
            ("original", {"level": "standard"}),
            ("original", {"level": "full", "packages": "ask"}),
        ]:
            denied = await remote_call(
                device, "control.set", {"patch": attempted, "confirmation": code}
            )
            assert denied.e is not None and denied.e.code == "confirm_required"
        allowed = await remote_call(
            "original", "control.set", {"patch": patch, "confirmation": code}
        )
        assert allowed.e is None
        assert (await call(client, "control.get", {}))["r"]["profile"]["level"] == "full"
        assert "e" not in await call(
            client, "control.set", {"patch": {"level": "restricted"}, "op_id": op_id()}
        )
        replay = await remote_call(
            "original", "control.set", {"patch": patch, "confirmation": code}
        )
        assert replay.e is not None and replay.e.code == "confirm_required"


async def test_local_confirmation_expires(tmp_path, monkeypatch):
    from sevn.contracts.frames import Req
    from sevn.control import confirmation
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    now = 0.0
    monkeypatch.setattr(confirmation, "time", SimpleNamespace(monotonic=lambda: now))
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="restricted"\n'
    ) as host:
        client = await owner_client(host)
        remote = Session.for_test(
            scope="owner", loopback=False, hub=host.hub, device_id="test-device"
        )
        patch = {"level": "full"}
        issued = await dispatch(
            remote, Req(t="req", id=op_id(), m="control.set", p={"patch": patch, "op_id": op_id()})
        )
        assert issued.e is not None and issued.e.code == "confirm_required"
        code = issued.e.data["code"]
        assert "e" not in await call(client, "control.confirm", {"code": code, "op_id": op_id()})
        now = 300.0
        denied = await dispatch(
            remote,
            Req(
                t="req",
                id=op_id(),
                m="control.set",
                p={"patch": patch, "confirmation": code, "op_id": op_id()},
            ),
        )
        assert denied.e is not None and denied.e.code == "confirm_required"
        assert (await call(client, "control.confirm", {"code": code, "op_id": op_id()}))["e"][
            "code"
        ] == "not_found"
        assert (await call(client, "control.get", {}))["r"]["profile"]["level"] == "restricted"


async def test_stale_extra_root_is_inert_and_owner_can_remove_it(tmp_path, monkeypatch):
    home = tmp_path / "host"
    root = tmp_path / "workspace"
    target = tmp_path / "replacement"
    for path in (home, root, target):
        path.mkdir()
    root = root.resolve()

    async with memory_host(
        home, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        added = await call(
            client, "control.set", {"patch": {"fs_extra_roots": [str(root)]}, "op_id": op_id()}
        )
        assert added["r"]["profile"]["fs_extra_roots"] == [str(root)]
        root.rmdir()
        removed = await call(client, "control.get", {})
        assert removed["r"]["profile"]["fs_extra_roots"] == []
        root.symlink_to(target, target_is_directory=True)
        redirected = await call(client, "control.get", {})
        assert redirected["r"]["profile"]["fs_extra_roots"] == []
        repaired = await call(
            client, "control.set", {"patch": {"fs_extra_roots": []}, "op_id": op_id()}
        )
        assert repaired["r"]["profile"]["fs_extra_roots"] == []


async def test_control_override_preserves_config_fields_and_audit(tmp_path, monkeypatch):
    config = '\n[host.control]\nlevel="standard"\nservices="never"\n'
    async with memory_host(tmp_path, monkeypatch, config_extra=config) as host:
        client = await owner_client(host)
        params = {"patch": {"packages": "never"}, "op_id": op_id()}
        for _ in range(2):
            assert "e" not in await call(client, "control.set", params)
        assert (tmp_path / "control.toml").is_file()
        result = (await call(client, "control.get", {}))["r"]
        assert result["profile"]["packages"] == result["profile"]["services"] == "never"
        assert result["sources"]["packages"] == "control.toml"
        assert result["sources"]["services"] == "config"
        assert "e" not in await call(
            client,
            "host.set_sandbox_mode",
            {"mode": "enforced", "confirm": "I understand", "op_id": op_id()},
        )
        actions = [row["action"] for row in fetch_all(tmp_path, "select action from audit_log")]
        assert actions.count("control.set") == 1
        assert "sandbox.mode" in actions


async def test_control_audit_records_old_and_new_values(tmp_path, monkeypatch):
    home, root = tmp_path / "host", tmp_path / "shared"
    home.mkdir()
    root.mkdir()
    async with memory_host(
        home, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        client = await owner_client(host)
        for patch in (
            {"docker_socket": True, "fs_extra_roots": [str(root)]},
            {"level": "restricted"},
            {"level": None},
        ):
            reply = await call(client, "control.set", {"patch": patch, "op_id": op_id()})
            assert "e" not in reply
        rows = (await call(client, "audit.list", {"limit": 10}))["r"]["rows"]
    first, second, third = (row["detail"] for row in rows if row["action"] == "control.set")
    assert first == {
        "fields": "docker_socket,fs_extra_roots",
        "level": "standard",
        "docker_socket.before": "false",
        "docker_socket.after": "true",
        "fs_extra_roots.before": "[]",
        "fs_extra_roots.after": f'["{root.resolve()}"]',
    }
    assert (second["level.before"], second["level.after"]) == ("standard", "restricted")
    # Cleared, so the level comes from config.toml again.
    assert (third["level.before"], third["level.after"]) == ("restricted", "standard")


@pytest.mark.parametrize("bad", ["root", "relative", "home", "host", "parent", "missing"])
async def test_disallowed_extra_roots(tmp_path, monkeypatch, bad):
    async with memory_host(tmp_path, monkeypatch) as host:
        path = {
            "root": "/",
            "relative": "relative",
            "home": str(Path.home()),
            "host": str(tmp_path),
            "parent": str(tmp_path.parent),
            "missing": str(tmp_path / "absent"),
        }[bad]
        result = await call(
            await owner_client(host),
            "control.set",
            {"patch": {"fs_extra_roots": [path]}, "op_id": op_id()},
        )
        assert result["e"]["code"] == "invalid_params" and result["e"]["message"]


def test_migrations_single_head():
    assert down_revision_of(revision_ending("_host_control"))
    assert script_head()


async def test_audit_survives_outbox_prune(tmp_path, monkeypatch):
    from datetime import timedelta

    async with memory_host(tmp_path, monkeypatch) as host:
        client = await owner_client(host)
        assert "e" not in await call(
            client, "control.set", {"patch": {"level": "restricted"}, "op_id": op_id()}
        )
        await host.outbox.prune(timedelta(0), 0)
        rows = (await call(client, "audit.list", {"limit": 10}))["r"]["rows"]
        assert any(row["action"] == "control.set" and row["outcome"] == "ok" for row in rows)


async def test_upgrade_from_previous_head(tmp_path, monkeypatch):
    import sqlite3

    from sevn.store.db import upgrade
    from support.chat import arm_home

    rev = revision_ending("_host_control")
    arm_home(monkeypatch, tmp_path)
    path = tmp_path / "sevn.db"
    url = f"sqlite+aiosqlite:///{path}"
    import asyncio

    from alembic import command
    from alembic.config import Config
    from support.repo import repo_root

    config = Config(str(repo_root() / "host" / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    await asyncio.to_thread(command.upgrade, config, down_revision_of(rev))
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO events(type,entity,payload,created_at) VALUES(?,?,?,?)",
            ("host.ping", "host", "{}", "2026-01-01"),
        )
    await upgrade(url)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT entity FROM events WHERE type='host.ping'").fetchone() == (
            "host",
        )
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"audit_log", "bot_fs_grants"} <= tables
