"""Plan 0080 W1.1 — remote access host contracts (pairing x25519/edge, DTLS, push migration)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import secrets
import shutil
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from support.memory import MemoryHost, collect_until_close, memory_host, recv_frame, send_frame
from support.migrations import down_revision_of, revision_ending, script_head
from support.pairing import (
    ORIGIN,
    authenticate,
    b64u,
    call,
    complete,
    complete_frame,
    hello,
    new_device,
    op_id,
    owner_client,
    register_methods,
    sign_auth,
    start_pairing,
    unb64u,
)
from support.repo import repo_root


@asynccontextmanager
async def _host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_extra: str = ""
) -> AsyncIterator[MemoryHost]:
    async with memory_host(tmp_path, monkeypatch, config_extra=config_extra) as host:
        register_methods()
        yield host


_TABLE_SQL = {
    "devices": "SELECT * FROM devices",
    "pairing_tickets": "SELECT * FROM pairing_tickets",
    "push_registrations": "SELECT * FROM push_registrations",
}


def _rows(db: Path, table: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(_TABLE_SQL[table]).fetchall()


def _columns(db: Path, table: str) -> list[str]:
    with sqlite3.connect(db) as connection:
        return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


def _x25519() -> tuple[str, bytes]:
    raw = (
        X25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    return b64u(raw), raw


def _complete_with_x25519(ticket: str, device: Any, *, name: str = "Phone") -> dict[str, Any]:
    frame = complete_frame(ticket, device, name=name)
    pubkey, _raw = _x25519()
    frame["device_pubkey_x25519"] = pubkey
    return frame


async def _dispatch(session: Any, method: str, params: dict[str, Any]) -> Any:
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch

    return await dispatch(session, Req(t="req", id="1", m=method, p=params))


# --- D2 pairing ------------------------------------------------------------------------------


async def test_pairing_start_requires_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.protocol.session import Session

    async with _host(tmp_path, monkeypatch) as host:
        for scope in ("read_only",):
            session = Session.for_test(scope=scope, loopback=True, hub=host.hub)
            res = await _dispatch(session, "pairing.start", {"op_id": op_id()})
            assert res.e is not None
            assert res.e.code == "forbidden"


async def test_pairing_scope_is_host_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote/member session can neither mint owner tickets nor pick a scope it was not given."""
    from sevn.contracts.errors import ProtocolError
    from sevn.protocol.session import Session

    async with _host(tmp_path, monkeypatch) as host:
        member = Session.for_test(
            scope="member", loopback=False, hub=host.hub, device_id="dev_remote_member"
        )
        owner = await _dispatch(member, "pairing.start", {"scope": "owner", "op_id": op_id()})
        assert owner.e is not None and owner.e.code == "forbidden"
        # Arbitrary scopes are rejected by params validation, not trusted from the client.
        bogus = await _dispatch(member, "pairing.start", {"scope": "admin", "op_id": op_id()})
        assert bogus.e is not None and bogus.e.code == "invalid_params"
        listed = await _dispatch(member, "pairing.start", {"scope": "read_only", "op_id": op_id()})
        assert listed.e is None and listed.r is not None
        # pair.complete carries no scope: the ticket's stored scope is what the device gets.
        device = new_device()
        paired = await complete(host, complete_frame(listed.r["ticket"], device))
        assert paired.scope == "read_only"
        with pytest.raises(ProtocolError):
            await complete(host, complete_frame(secrets.token_urlsafe(32), new_device()))


async def test_ticket_single_use_ttl_and_host_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.errors import ProtocolError
    from sevn.identity import pairing
    from sevn.identity.keys import HostIdentity

    base = datetime.now(UTC)
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        once = await start_pairing(owner)
        await complete(host, complete_frame(once["ticket"], new_device()))
        with pytest.raises(ProtocolError):
            await complete(host, complete_frame(once["ticket"], new_device()))
        # A ticket bound to another host id is refused.
        other = Ed25519PrivateKey.generate()
        other_pub = other.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        other_identity = HostIdentity(
            public_key=other_pub,
            host_id="host_other_000000000000000000",
            host_pubkey_fp="other-fp",
            _key=other,
        )
        fresh = await start_pairing(owner)
        from sevn.contracts.frames import PairComplete

        frame = PairComplete.model_validate(complete_frame(fresh["ticket"], new_device()))
        with pytest.raises(ProtocolError):
            await pairing.complete(frame, identity=other_identity)
        # TTL is ten minutes.
        monkeypatch.setattr(
            pairing,
            "utcnow",
            lambda: base + timedelta(minutes=11),
        )
        from sevn.contracts.frames import PairComplete

        expired = PairComplete.model_validate(complete_frame(fresh["ticket"], new_device()))
        with pytest.raises(ProtocolError):
            await pairing.complete(expired, identity=host.hub.identity)


async def test_ticket_burned_after_5_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.errors import ProtocolError
    from sevn.identity.pairing import CROCKFORD

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        for _ in range(5):
            wrong = "".join(secrets.choice(CROCKFORD) for _ in range(8))
            while wrong == started["short_code"]:
                wrong = "".join(secrets.choice(CROCKFORD) for _ in range(8))
            with pytest.raises(ProtocolError) as exc:
                await complete(host, complete_frame(wrong, new_device()))
            assert exc.value.code == "unauthorized"
        with pytest.raises(ProtocolError) as exc:
            await complete(host, complete_frame(started["short_code"], new_device()))
        assert exc.value.code == "unauthorized"
        assert exc.value.message == "invalid pairing ticket"


async def test_host_rate_limit_20_per_hour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.contracts.errors import ProtocolError
    from sevn.identity.pairing import CROCKFORD

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        for _ in range(20):
            wrong = "".join(secrets.choice(CROCKFORD) for _ in range(8))
            while wrong == started["short_code"]:
                wrong = "".join(secrets.choice(CROCKFORD) for _ in range(8))
            with pytest.raises(ProtocolError) as exc:
                await complete(host, complete_frame(wrong, new_device()))
            assert exc.value.code == "unauthorized"
        fresh = await start_pairing(owner)
        with pytest.raises(ProtocolError) as exc:
            await complete(host, complete_frame(fresh["short_code"], new_device()))
        assert exc.value.code == "rate_limited"
        assert exc.value.message == "too many pairing attempts"


async def test_pair_complete_pins_device_and_stores_both_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.errors import ProtocolError

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        pubkey_x, raw_x = _x25519()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = pubkey_x
        paired = await complete(host, frame)
        rows = _rows(tmp_path / "sevn.db", "devices")
        columns = _columns(tmp_path / "sevn.db", "devices")
        stored = dict(
            zip(columns, next(row for row in rows if row[0] == paired.device_id), strict=True)
        )
        assert stored["pubkey_ed25519"] == device.pubkey
        assert stored["pubkey_x25519"] == b64u(raw_x)
        # The host returns the host key for pinning.
        assert paired.host_pubkey == b64u(host.hub.identity.public_key)
        # A malformed X25519 key is refused and stores nothing.
        started2 = await start_pairing(owner)
        bad = complete_frame(started2["ticket"], new_device())
        bad["device_pubkey_x25519"] = b64u(b"\x01" * 31)
        with pytest.raises((ProtocolError, ValueError)):
            await complete(host, bad)
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1


async def test_qr_uri_carries_edge_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _host(tmp_path, monkeypatch, '\n[edge]\nurl = "https://edge.example"\n') as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        query = parse_qs(urlsplit(started["qr_uri"]).query)
        assert query["e"] == ["https://edge.example"]
        assert started["qr_uri"].startswith("sevn://pair?")


async def test_revoke_closes_sessions_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        pubkey_x, _raw = _x25519()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = pubkey_x
        paired = await complete(host, frame)
        device.id = paired.device_id
        device.scope = paired.scope
        client, _session = host.open_remote()
        await authenticate(host, client, device)
        revoked = await call(owner, "devices.revoke", {"id": device.id, "op_id": op_id()})
        assert revoked["r"]["revoked_at"] is not None
        closed = await asyncio.wait_for(client.wait_closed(), 1.0)
        assert closed == (4003, "revoked")
        columns = _columns(tmp_path / "sevn.db", "devices")
        row = next(
            row
            for row in _rows(tmp_path / "sevn.db", "devices")
            if row[columns.index("id")] == device.id
        )
        assert row[columns.index("revoked_at")] is not None
        # Revocation persists across a fresh auth attempt.
        client2, _session2 = host.open_remote()
        await send_frame(client2, hello(device.id))
        challenge = await recv_frame(client2)
        assert challenge["t"] == "challenge"
        await send_frame(
            client2,
            {
                "t": "auth",
                "device_sig": sign_auth(
                    device.key,
                    unb64u(challenge["nonce"]),
                    ORIGIN,
                    host.hub.identity.host_pubkey_fp,
                ),
            },
        )
        closed2 = await asyncio.wait_for(client2.wait_closed(), 1.0)
        assert closed2 == (4001, "unauthorized")


async def test_vectors_python() -> None:
    from sevn.identity import handshake

    doc = json.loads((repo_root() / "contracts" / "vectors" / "handshake.json").read_text())
    assert "test-only" in doc["description"].lower()
    host_cert = bytes.fromhex(doc["host"]["cert_hex"])
    device_cert = bytes.fromhex(doc["device"]["cert_hex"])
    assert handshake.dtls_fingerprint(host_cert) == doc["host"]["dtls_fp"]
    assert handshake.dtls_fingerprint(device_cert) == doc["device"]["dtls_fp"]
    host_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(doc["host"]["seed_hex"]))
    device_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(doc["device"]["seed_hex"]))
    host_fp = doc["host"]["dtls_fp"]
    client_fp = doc["device"]["dtls_fp"]
    for case in doc["cases"]:
        nonce = handshake.unb64u(case["nonce"])
        assert len(nonce) == 32
        assert (
            handshake.dtls_challenge_message(nonce, client_fp, host_fp).hex()
            == case["challenge_message_hex"]
        )
        assert (
            handshake.dtls_auth_message(nonce, host_fp, client_fp).hex() == case["auth_message_hex"]
        )
        assert (
            handshake.sign_dtls_challenge(host_key, nonce, client_fp, host_fp) == case["host_sig"]
        )
        assert handshake.sign_dtls_auth(device_key, nonce, host_fp, client_fp) == case["device_sig"]
        handshake.verify_dtls_challenge(
            handshake.raw_public(host_key), nonce, client_fp, host_fp, case["host_sig"]
        )
        handshake.verify_dtls_auth(
            handshake.raw_public(device_key), nonce, host_fp, client_fp, case["device_sig"]
        )
        # A changed fingerprint or nonce fails.
        with pytest.raises(handshake.BadSignature):
            handshake.verify_dtls_challenge(
                handshake.raw_public(host_key),
                nonce,
                "0" * 64,
                host_fp,
                case["host_sig"],
            )
    # Browser stats form ("sha-256 AB:CD:…") normalizes to the same lowercase hex.
    colon = "sha-256 " + ":".join(host_fp.upper()[i : i + 2] for i in range(0, 64, 2))
    assert handshake.normalize_dtls_fp(colon) == host_fp


async def test_dtls_vectors_script_reproduces_file() -> None:
    script = repo_root() / "scripts" / "gen_vectors.py"
    spec = importlib.util.spec_from_file_location("sevn_gen_vectors_0080", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.render_dtls_vectors() == (
        repo_root() / "contracts" / "vectors" / "handshake.json"
    ).read_text(encoding="utf-8")


async def test_replayed_nonce_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.identity import handshake

    async with _host(tmp_path, monkeypatch) as host:
        fixed = b"r" * 32
        monkeypatch.setattr(handshake, "new_nonce", lambda: fixed)
        first, _session = host.open_remote()
        await send_frame(first, hello("dev_1"))
        challenge = await recv_frame(first)
        assert challenge["t"] == "challenge"
        second, _session2 = host.open_remote()
        await send_frame(second, hello("dev_1"))
        _, closed = await collect_until_close(second)
        assert (closed.code, closed.reason) == (4001, "unauthorized")


# --- K-MIG -----------------------------------------------------------------------------------


async def test_migrations_single_head() -> None:
    make = shutil.which("make")
    assert make is not None, "make must be on PATH"
    process = await asyncio.create_subprocess_exec(
        make,
        "db-heads",
        cwd=repo_root(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    head = script_head()
    assert head in stdout.decode(), stdout.decode()


def test_push_registrations_migration_upgrade(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    revision = revision_ending("push_registrations")
    versions = repo_root() / "host/src/sevn/store/migrations/versions"
    matches = sorted(versions.glob("*_push_registrations.py"))
    assert len(matches) == 1, matches
    module_spec = importlib.util.spec_from_file_location("sevn_push_migration", matches[0])
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    assert module.revision == revision
    assert module.down_revision == down_revision_of(revision)
    text = matches[0].read_text(encoding="utf-8")
    assert "sevn.store.models" not in text

    db = tmp_path / "sevn.db"
    cfg = _alembic_config()
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, down_revision_of(revision))
    stamp = "2026-12-01 09:00:00.000000+00:00"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO devices (id, name, platform, pubkey_ed25519, pubkey_x25519, scope,"
            " created_at, last_seen, revoked_at, caps)"
            " VALUES (?, ?, ?, ?, NULL, ?, ?, NULL, NULL, NULL)",
            ("dev_fixture", "Fixture phone", "web", "pk", "member", stamp),
        )
    command.upgrade(cfg, "head")
    with sqlite3.connect(db) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        devices = connection.execute("SELECT id, name FROM devices").fetchall()
    assert version == [(script_head(),)]
    assert "push_registrations" in tables
    assert devices == [("dev_fixture", "Fixture phone")]


async def test_dtls_session_handshake_uses_both_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import handshake
    from sevn.protocol.session import Session
    from sevn.transports.memory import pair
    from support.pairing import raw_public

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        pubkey_x, _raw_x = _x25519()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = pubkey_x
        paired = await complete(host, frame)
        device.id = paired.device_id
        client_fp = handshake.dtls_fingerprint(b"client-dtls-cert")
        host_fp = handshake.dtls_fingerprint(b"host-dtls-cert")
        client, server = pair()
        session = Session(
            server,
            host.hub,
            token=host.token,
            queue_limit=host.queue_limit,
            loopback=False,
            allowed_hosts=(),
            dtls_fingerprints=(client_fp, host_fp),
        )
        task = asyncio.create_task(session.run())
        try:
            await send_frame(
                client,
                {
                    "t": "hello",
                    "proto": [1, 1],
                    "client": "web",
                    "device": device.id,
                    "last_seq": 0,
                    "caps": [],
                },
            )
            challenge = await recv_frame(client)
            assert challenge["t"] == "challenge"
            nonce = handshake.unb64u(challenge["nonce"])
            handshake.verify_dtls_challenge(
                raw_public_from_identity(host.hub.identity),
                nonce,
                client_fp,
                host_fp,
                challenge["host_sig"],
            )
            # The origin-era signature does not verify in the DTLS-bound handshake.
            with pytest.raises(handshake.BadSignature):
                handshake.verify_dtls_challenge(
                    raw_public_from_identity(host.hub.identity),
                    nonce,
                    "0" * 64,
                    host_fp,
                    challenge["host_sig"],
                )
            auth = handshake.sign_dtls_auth(device.key, nonce, host_fp, client_fp)
            await send_frame(client, {"t": "auth", "device_sig": auth})
            welcome = await recv_frame(client)
            assert welcome["t"] == "welcome"
            assert session.scope == "member"
            assert device.id == device.id
            assert raw_public(device.key)
        finally:
            await session.close(1000, "test done")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def raw_public_from_identity(identity: Any) -> bytes:
    from sevn.identity.keys import HostIdentity

    assert isinstance(identity, HostIdentity)
    return identity.public_key
