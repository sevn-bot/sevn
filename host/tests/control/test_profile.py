"""The owner-visible host profile and its persistent audit trail (plan 0035)."""

from pathlib import Path

import pytest
from support.chat import fetch_all
from support.memory import memory_host
from support.migrations import down_revision_of, revision_ending, script_head
from support.pairing import call, op_id, owner_client, register_methods

pytestmark = pytest.mark.xfail(reason="green after W2", strict=False)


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
