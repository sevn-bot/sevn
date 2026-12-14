"""Advertised device capabilities and owner grants (plan 0085 D2, D3, K-MIG).

Contracts pinned here (see ``.ignorelocal/test-plans/0085-device-capabilities.md``):
- Frame ``sevn.contracts.frames.DeviceCaps`` (``t = "device.caps"``, ``caps: list[str]``), in
  ``FRAME_MODELS`` and the ``Frame`` union.
- After a paired device passes the D3 handshake, the host stores its ``hello.caps`` entries that
  name a D1 capability (``device.camera``, ``device.location``, ``device.notify``,
  ``device.screen``, ``device.files``, ``device.shell``, ``device.contacts``, ``device.calendar``)
  on ``devices.caps`` (JSON list) and sets ``last_seen``. Other entries (``agui_events``, unknown
  ``device.*``) are not stored. A later ``device.caps`` frame replaces the list.
- A loopback token or cookie session has no device record: its ``hello.caps`` and ``device.caps``
  change nothing, even when ``hello.device`` names a paired device.
- ``DeviceRecord.caps: list[str]`` (``devices.list``, ``devices.self``).
- Owner methods ``device_grants.list(device_id?, bot_id?) -> {"grants": [DeviceGrantRecord]}``
  (live grants only), ``device_grants.grant(device_id, bot_id, cap, options?, op_id)`` and
  ``device_grants.revoke(id, op_id) -> DeviceGrantRecord``. ``DeviceGrantRecord`` has
  ``id, device_id, bot_id, cap, options, granted_at, revoked_at``. One live grant per
  ``(device_id, bot_id, cap)``. Bad cap -> ``invalid_params``; unknown device, bot or grant ->
  ``not_found``.
- ``sevn.devices.grants.live_grant(device_id, bot_id, cap) -> DeviceGrantRecord | None``.
- Revoking a device (protocol or ``sevn devices revoke``) sets ``revoked_at`` on its grants.
- K-MIG: ``host/src/sevn/store/migrations/versions/0017_device_grants.py``, revision
  ``0017_device_grants``, chained onto ``0016_routines``: ``devices.caps`` and
  ``device_grants(id, device_id, bot_id, cap, options, granted_at, revoked_at)``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import subprocess
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from support.chat import arm_home
from support.devices import connect_device, hello_frame, stored_caps, wait_caps
from support.memory import MemoryHost, memory_host, recv_frame, send_frame
from support.migrations import down_revision_of, revision_ending, script_head
from support.pairing import (
    ORIGIN,
    Device,
    call,
    new_device,
    op_id,
    owner_client,
    pair_device,
    register_methods,
    sign_auth,
    unb64u,
)
from support.repo import repo_root

pytestmark = pytest.mark.xfail(strict=False, reason="green after W2")

GRANTS_SUFFIX = "_device_grants"
GRANT_COLUMNS = {"id", "device_id", "bot_id", "cap", "options", "granted_at", "revoked_at"}
RECORD_FIELDS = GRANT_COLUMNS


@asynccontextmanager
async def _host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MemoryHost]:
    arm_home(monkeypatch, tmp_path)
    async with memory_host(tmp_path, monkeypatch) as host:
        register_methods()
        yield host


async def _bot(owner: Any, name: str = "Nimbus") -> str:
    res = await call(owner, "bots.create", {"name": name, "op_id": op_id()})
    assert "r" in res, res
    return str(res["r"]["id"])


async def _grant(
    owner: Any,
    device_id: str,
    bot_id: str,
    cap: str,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "device_id": device_id,
        "bot_id": bot_id,
        "cap": cap,
        "op_id": op_id(),
    }
    if options is not None:
        params["options"] = options
    return await call(owner, "device_grants.grant", params)


async def _live(owner: Any, **filters: str) -> list[dict[str, Any]]:
    res = await call(owner, "device_grants.list", filters)
    assert "r" in res, res
    grants = res["r"]["grants"]
    assert isinstance(grants, list)
    return grants


async def _dispatch(session: Any, method: str, params: dict[str, Any]) -> Any:
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch

    return await dispatch(session, Req(t="req", id="1", m=method, p=params))


def _remote(host: MemoryHost, *, scope: str, device_id: str) -> Any:
    from sevn.protocol.session import Session

    return Session.for_test(scope=scope, loopback=False, hub=host.hub, device_id=device_id)


def _grant_rows(home: Path, device_id: str) -> list[sqlite3.Row]:
    with sqlite3.connect(home / "sevn.db") as connection:
        connection.row_factory = sqlite3.Row
        return list(
            connection.execute(
                "SELECT id, cap, revoked_at FROM device_grants WHERE device_id = ? ORDER BY id",
                (device_id,),
            )
        )


def _last_seen(home: Path, device_id: str) -> str | None:
    with sqlite3.connect(home / "sevn.db") as connection:
        row = connection.execute(
            "SELECT last_seen FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
    assert row is not None
    return row[0]


# --- frames ---------------------------------------------------------------------------------


def test_device_caps_frame_round_trips() -> None:
    from sevn.contracts.frames import FRAME_MODELS, DeviceCaps, FrameError, dump, parse

    frame = parse('{"t":"device.caps","caps":["device.camera","device.files"]}')
    assert isinstance(frame, DeviceCaps)
    assert frame.caps == ["device.camera", "device.files"]
    assert json.loads(dump(frame)) == {
        "t": "device.caps",
        "caps": ["device.camera", "device.files"],
    }
    assert DeviceCaps in FRAME_MODELS
    with pytest.raises(FrameError):
        parse('{"t":"device.caps","caps":"device.camera"}')
    with pytest.raises(FrameError):
        parse('{"t":"device.caps"}')


# --- advertise (D2) -------------------------------------------------------------------------


async def test_hello_caps_are_stored_after_device_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        assert stored_caps(tmp_path, phone.id) == []
        await connect_device(host, phone, caps=["agui_events", "device.camera", "device.location"])
        await wait_caps(tmp_path, phone.id, {"device.camera", "device.location"})
        assert _last_seen(tmp_path, phone.id) is not None


@pytest.mark.parametrize(
    ("advertised", "kept"),
    [
        (["agui_events", "files"], set()),
        (["device.teleport", "device.camera"], {"device.camera"}),
        (["device.shell", "device.shell", "camera"], {"device.shell"}),
        (
            [
                "device.camera",
                "device.location",
                "device.notify",
                "device.screen",
                "device.files",
                "device.shell",
                "device.contacts",
                "device.calendar",
            ],
            {
                "device.camera",
                "device.location",
                "device.notify",
                "device.screen",
                "device.files",
                "device.shell",
                "device.contacts",
                "device.calendar",
            },
        ),
    ],
)
async def test_only_known_device_caps_are_stored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    advertised: list[str],
    kept: set[str],
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        await connect_device(host, phone, caps=advertised)
        seen = await wait_caps(tmp_path, phone.id, kept)
        assert len(seen) == len(set(seen)), seen


async def test_failed_device_auth_stores_no_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Caps are stored only after the device proves its key: a bad signature changes nothing."""
    from sevn.transports.base import ConnectionClosed

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        impostor = Device(key=new_device().key, id=phone.id)
        client, _session = host.open_remote()
        await send_frame(client, hello_frame(phone.id, ["device.camera", "device.shell"]))
        challenge = await recv_frame(client)
        assert challenge["t"] == "challenge"
        identity = host.hub.identity
        signature = sign_auth(
            impostor.key, unb64u(challenge["nonce"]), ORIGIN, identity.host_pubkey_fp
        )
        await send_frame(client, {"t": "auth", "device_sig": signature})
        with pytest.raises(ConnectionClosed):
            while True:
                await recv_frame(client)
        assert stored_caps(tmp_path, phone.id) == []


async def test_device_caps_frame_replaces_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        device = await connect_device(host, phone, caps=["device.camera"])
        await wait_caps(tmp_path, phone.id, {"device.camera"})
        first_seen = _last_seen(tmp_path, phone.id)
        assert first_seen is not None

        await send_frame(device, {"t": "device.caps", "caps": ["device.location", "device.notify"]})
        await wait_caps(tmp_path, phone.id, {"device.location", "device.notify"})
        later_seen = _last_seen(tmp_path, phone.id)
        assert later_seen is not None
        assert later_seen >= first_seen

        # The session stays usable, and devices.self shows the stored list.
        me = await call(device, "devices.self", {})
        assert "r" in me, me
        assert set(me["r"]["caps"]) == {"device.location", "device.notify"}

        await send_frame(device, {"t": "device.caps", "caps": []})
        await wait_caps(tmp_path, phone.id, set())
        me = await call(device, "devices.self", {})
        assert me["r"]["caps"] == []


async def test_devices_list_shows_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        laptop = await pair_device(host, owner, name="Laptop")
        await connect_device(host, phone, caps=["device.camera", "device.files"])
        await wait_caps(tmp_path, phone.id, {"device.camera", "device.files"})
        listed = await call(owner, "devices.list", {})
        rows = {row["id"]: row for row in listed["r"]["devices"]}
        assert set(rows[phone.id]["caps"]) == {"device.camera", "device.files"}
        assert rows[laptop.id]["caps"] == []


def _open_cookie(host: MemoryHost) -> Any:
    from sevn.protocol.session import Session
    from sevn.transports.memory import pair

    client, server = pair()
    session = Session(
        server,
        host.hub,
        token=host.token,
        queue_limit=host.queue_limit,
        cookie=host.token,
        loopback=True,
    )
    host.tasks.append(asyncio.create_task(session.run()))
    host.clients.append(client)
    return client


@pytest.mark.parametrize("auth", ["token", "cookie"])
async def test_loopback_sessions_offer_no_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth: str
) -> None:
    """D2: a loopback token or cookie session has no device record, so it offers nothing,
    even when its ``hello.device`` names a paired device."""
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        caps = ["agui_events", "device.camera", "device.shell"]
        hello = hello_frame(phone.id, caps)
        if auth == "token":
            client, _session = host.open()
            await send_frame(client, hello)
            await send_frame(client, {"t": "auth", "token": host.token})
        else:
            client = _open_cookie(host)
            await send_frame(client, hello)
        welcome = await recv_frame(client)
        assert welcome["t"] == "welcome", welcome
        await send_frame(client, {"t": "device.caps", "caps": ["device.camera"]})
        # The session is still open and answers, so both frames were handled.
        listed = await call(client, "devices.list", {})
        assert "r" in listed, listed
        assert all(row["caps"] == [] for row in listed["r"]["devices"])
        assert stored_caps(tmp_path, phone.id) == []
        with sqlite3.connect(tmp_path / "sevn.db") as connection:
            raw = [row[0] for row in connection.execute("SELECT caps FROM devices")]
        assert all(value in (None, "[]") for value in raw), raw


# --- grants (D3) ----------------------------------------------------------------------------


async def test_grant_list_and_revoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner, "Nimbus")
        other_bot = await _bot(owner, "Cirrus")

        camera = await _grant(owner, phone.id, bot_id, "device.camera")
        assert "r" in camera, camera
        record = camera["r"]
        assert set(record) >= RECORD_FIELDS
        assert record["device_id"] == phone.id
        assert record["bot_id"] == bot_id
        assert record["cap"] == "device.camera"
        assert record["options"] == {}
        assert record["granted_at"]
        assert record["revoked_at"] is None
        location = await _grant(owner, phone.id, bot_id, "device.location", {"precise": True})
        assert location["r"]["options"] == {"precise": True}

        by_device = await _live(owner, device_id=phone.id)
        assert {row["cap"] for row in by_device} == {"device.camera", "device.location"}
        by_bot = await _live(owner, bot_id=bot_id)
        assert {row["id"] for row in by_bot} == {camera["r"]["id"], location["r"]["id"]}
        assert await _live(owner, bot_id=other_bot) == []
        assert {row["id"] for row in await _live(owner)} == {
            camera["r"]["id"],
            location["r"]["id"],
        }

        revoked = await call(
            owner, "device_grants.revoke", {"id": camera["r"]["id"], "op_id": op_id()}
        )
        assert "r" in revoked, revoked
        assert revoked["r"]["id"] == camera["r"]["id"]
        assert revoked["r"]["revoked_at"] is not None
        remaining = await _live(owner, device_id=phone.id)
        assert [row["cap"] for row in remaining] == ["device.location"]
        # Revoked grants stay in the table with ``revoked_at`` set; they are never deleted.
        rows = {row["id"]: row for row in _grant_rows(tmp_path, phone.id)}
        assert rows[camera["r"]["id"]]["revoked_at"] is not None


async def test_grant_methods_are_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.methods import METHODS
    from sevn.protocol.registry import _registry

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner)
        granted = await _grant(owner, phone.id, bot_id, "device.camera")
        grant_id = granted["r"]["id"]

        for name, mutating in (
            ("device_grants.list", False),
            ("device_grants.grant", True),
            ("device_grants.revoke", True),
        ):
            assert _registry[name].scope == "owner", name
            assert METHODS[name].mutating is mutating, name

        reader = _remote(host, scope="read_only", device_id=phone.id)
        for method, params in (
            ("device_grants.list", {}),
            (
                "device_grants.grant",
                {"device_id": phone.id, "bot_id": bot_id, "cap": "device.shell", "op_id": op_id()},
            ),
            ("device_grants.revoke", {"id": grant_id, "op_id": op_id()}),
        ):
            res = await _dispatch(reader, method, params)
            assert res.e is not None, method
            assert res.e.code == "forbidden", method
        assert {row["cap"] for row in await _live(owner)} == {"device.camera"}

        missing_op = await call(
            owner,
            "device_grants.grant",
            {"device_id": phone.id, "bot_id": bot_id, "cap": "device.shell"},
        )
        assert missing_op["e"]["code"] == "op_id_required"


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("unknown_cap", "invalid_params"),
        ("bare_cap", "invalid_params"),
        ("unknown_device", "not_found"),
        ("unknown_bot", "not_found"),
    ],
)
async def test_grant_refuses_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, code: str
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner)
        device_id, bot, cap = phone.id, bot_id, "device.camera"
        if case == "unknown_cap":
            cap = "device.teleport"
        elif case == "bare_cap":
            cap = "camera"
        elif case == "unknown_device":
            device_id = "dev_missing"
        else:
            bot = "bot_missing"
        res = await _grant(owner, device_id, bot, cap)
        assert "e" in res, res
        assert res["e"]["code"] == code
        assert res["e"]["message"]
        assert await _live(owner) == []


async def test_revoke_unknown_grant_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        res = await call(owner, "device_grants.revoke", {"id": "dgr_missing", "op_id": op_id()})
        assert res["e"]["code"] == "not_found"


async def test_one_live_grant_per_device_bot_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner)
        first = await _grant(owner, phone.id, bot_id, "device.location")
        assert "r" in first, first
        second = await _grant(owner, phone.id, bot_id, "device.location", {"precise": True})
        assert "r" in second, second
        live = await _live(owner, device_id=phone.id, bot_id=bot_id)
        assert len(live) == 1, live
        assert live[0]["cap"] == "device.location"
        assert live[0]["options"] == {"precise": True}


async def test_live_grant_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W3's router asks ``live_grant``; it sees only an unrevoked grant for that exact triple."""
    from sevn.devices.grants import live_grant

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner, "Nimbus")
        other_bot = await _bot(owner, "Cirrus")
        granted = await _grant(owner, phone.id, bot_id, "device.location", {"precise": True})

        found = await live_grant(phone.id, bot_id, "device.location")
        assert found is not None
        assert found.id == granted["r"]["id"]
        assert found.options == {"precise": True}
        assert await live_grant(phone.id, other_bot, "device.location") is None
        assert await live_grant(phone.id, bot_id, "device.camera") is None

        await call(owner, "device_grants.revoke", {"id": granted["r"]["id"], "op_id": op_id()})
        assert await live_grant(phone.id, bot_id, "device.location") is None


async def test_revoking_a_device_revokes_its_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        laptop = await pair_device(host, owner, name="Laptop")
        bot_id = await _bot(owner)
        for cap in ("device.camera", "device.location"):
            assert "r" in await _grant(owner, phone.id, bot_id, cap)
        assert "r" in await _grant(owner, laptop.id, bot_id, "device.shell")

        revoked = await call(owner, "devices.revoke", {"id": phone.id, "op_id": op_id()})
        assert revoked["r"]["revoked_at"] is not None

        assert await _live(owner, device_id=phone.id) == []
        phone_rows = _grant_rows(tmp_path, phone.id)
        assert len(phone_rows) == 2
        assert all(row["revoked_at"] is not None for row in phone_rows)
        assert [row["cap"] for row in await _live(owner, device_id=laptop.id)] == ["device.shell"]


def test_cli_device_revoke_revokes_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline CLI shares the domain revoke, so grants go with the device there too."""
    from typer.testing import CliRunner

    seeded: dict[str, str] = {}

    async def seed(host: MemoryHost) -> None:
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot_id = await _bot(owner)
        assert "r" in await _grant(owner, phone.id, bot_id, "device.files")
        seeded["phone"] = phone.id

    asyncio.run(_with_host(tmp_path, monkeypatch, seed))

    from sevn.cli import app

    result = CliRunner().invoke(
        app, ["devices", "revoke", seeded["phone"], "--home", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    rows = _grant_rows(tmp_path, seeded["phone"])
    assert len(rows) == 1
    assert rows[0]["revoked_at"] is not None


async def _with_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: Callable[[MemoryHost], Any],
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        await body(host)


# --- K-MIG ----------------------------------------------------------------------------------


def test_migrations_single_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    completed = subprocess.run(
        ["make", "db-heads"],  # noqa: S607 — the repo Makefile target CI runs
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert script_head() in completed.stdout, completed.stdout
    revision = revision_ending(GRANTS_SUFFIX)
    scripts = ScriptDirectory.from_config(Config(str(repo_root() / "host" / "alembic.ini")))
    history = [rev.revision for rev in scripts.walk_revisions(head=script_head())]
    assert revision in history
    # This plan's revision sits above 0016_routines (a K-MIG re-chain keeps that true).
    ancestors = [rev.revision for rev in scripts.walk_revisions(head=revision)]
    assert "0016_routines" in ancestors

    versions = repo_root() / "host/src/sevn/store/migrations/versions"
    matches = sorted(versions.glob(f"*{GRANTS_SUFFIX}.py"))
    assert len(matches) == 1, matches
    spec = importlib.util.spec_from_file_location("sevn_device_grants_migration", matches[0])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == revision
    assert matches[0].stem == revision
    assert module.down_revision == down_revision_of(revision)
    text = matches[0].read_text(encoding="utf-8")
    assert "sevn.store.models" not in text, "migrations are frozen DDL"


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    """A database at the previous head (0016_routines) holding rows upgrades; the rows survive."""
    from alembic import command
    from sevn.store.db import _alembic_config

    db = tmp_path / "sevn.db"
    cfg = _alembic_config()
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    revision = revision_ending(GRANTS_SUFFIX)
    command.upgrade(cfg, down_revision_of(revision))
    stamp = "2026-12-01 09:00:00.000000+00:00"
    with sqlite3.connect(db) as connection:
        connection.execute(
            """
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'ask', 'bots/fixture', 0, 0, 'owner', ?, ?)
            """,
            (stamp, stamp),
        )
        connection.execute(
            """
            INSERT INTO routines (id, bot_id, name, schedule, timezone, text, status,
                created_at, updated_at, trigger_kind)
            VALUES ('rtn_fixture', 'bot_fixture', 'Morning scan', '0 8 * * *', 'Europe/Amsterdam',
                'Scan the inbox', 'active', ?, ?, 'cron')
            """,
            (stamp, stamp),
        )
        connection.execute(
            """
            INSERT INTO devices (id, name, platform, pubkey_ed25519, pubkey_x25519, scope,
                created_at, last_seen, revoked_at)
            VALUES ('dev_fixture', 'Fixture phone', 'web', 'cHVia2V5', NULL, 'member', ?, ?, NULL)
            """,
            (stamp, stamp),
        )
        connection.execute(
            "INSERT INTO audit_log (at, actor, device_id, bot_id, action, detail, outcome)"
            " VALUES (?, 'owner', 'dev_fixture', NULL, 'control.set', '{}', 'ok')",
            (stamp,),
        )
    command.upgrade(cfg, "head")
    with sqlite3.connect(db) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        bot = connection.execute("SELECT id, name FROM bots").fetchall()
        routine = connection.execute("SELECT id, schedule, status FROM routines").fetchall()
        device = connection.execute(
            "SELECT id, name, scope, last_seen, caps FROM devices"
        ).fetchall()
        audit = connection.execute("SELECT action, device_id FROM audit_log").fetchall()
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        grant_columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(device_grants)")
        }
        device_columns = {row[1] for row in connection.execute("PRAGMA table_info(devices)")}
        connection.execute(
            "INSERT INTO device_grants (id, device_id, bot_id, cap, options, granted_at,"
            " revoked_at) VALUES ('dgr_fixture', 'dev_fixture', 'bot_fixture', 'device.camera',"
            " '{}', ?, NULL)",
            (stamp,),
        )
        grants = connection.execute("SELECT id, cap, revoked_at FROM device_grants").fetchall()
    assert version == [(script_head(),)]
    assert bot == [("bot_fixture", "Fixture")]
    assert routine == [("rtn_fixture", "0 8 * * *", "active")]
    assert [row[:4] for row in device] == [("dev_fixture", "Fixture phone", "member", stamp)]
    old_caps = device[0][4]
    assert old_caps is None or json.loads(old_caps) == [], old_caps
    assert audit == [("control.set", "dev_fixture")]
    assert "device_grants" in tables
    assert set(grant_columns) == GRANT_COLUMNS
    assert grant_columns["revoked_at"][3] == 0, "revoked_at is nullable"
    for name in ("id", "device_id", "bot_id", "cap", "granted_at"):
        assert grant_columns[name][3] == 1 or grant_columns[name][5] == 1, name
    assert "caps" in device_columns
    assert grants == [("dgr_fixture", "device.camera", None)]
