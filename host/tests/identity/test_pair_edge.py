"""Edge pairing crypto and host-side single-use pairing (plan 0080 follow-up)."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sevn.identity.keys import HostIdentity
from support.memory import MemoryHost, memory_host
from support.pair_edge import (
    b64u,
    build_hello,
    derive,
    fingerprint,
    load_vectors,
    open_response,
    raw_pub,
    seal_response,
    unb64u,
)
from support.pairing import (
    complete_frame,
    new_device,
    owner_client,
    register_methods,
    start_pairing,
)


@asynccontextmanager
async def _host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MemoryHost]:
    async with memory_host(tmp_path, monkeypatch) as host:
        register_methods()
        yield host


def _rows(db: Path, table: str) -> list[tuple[object, ...]]:
    queries = {
        "devices": "SELECT * FROM devices",
        "pairing_tickets": "SELECT * FROM pairing_tickets",
    }
    query = queries.get(table)
    if query is None:
        raise AssertionError(f"unexpected table {table}")
    with sqlite3.connect(db) as connection:
        return connection.execute(query).fetchall()


def _device_fields(device: Any, *, name: str = "Phone", platform: str = "web") -> dict[str, Any]:
    return {
        "device_pubkey_ed25519": device.pubkey,
        "device_name": name,
        "platform": platform,
    }


def test_pair_edge_vectors_match_reference() -> None:
    from sevn.identity import pair_edge
    from sevn.identity.keys import HostIdentity

    doc = load_vectors()
    assert "test-only" in doc["description"].lower()
    ticket = doc["ticket"]
    host_id = doc["host_id"]
    derived = derive(ticket, host_id)
    assert derived["digest"].hex() == doc["ticket_hash_hex"]
    assert derived["pair_id"] == doc["pair_id"]
    assert derived["d2h"].hex() == doc["device_to_host_key_hex"]
    assert derived["h2d"].hex() == doc["host_to_device_key_hex"]

    # Product derivation matches the independent reference and committed vectors.
    product = pair_edge.derive_keys(bytes.fromhex(doc["ticket_hash_hex"]), host_id)
    assert product.pair_id == doc["pair_id"]
    assert product.device_to_host.hex() == doc["device_to_host_key_hex"]
    assert product.host_to_device.hex() == doc["host_to_device_key_hex"]

    nonce = unb64u(doc["nonce"])
    hello = pair_edge.seal_request_with_digest(
        bytes.fromhex(doc["ticket_hash_hex"]),
        host_id,
        doc["request"]["fields"],
        nonce,
    )
    assert hello == doc["request"]["hello"]
    opened = pair_edge.open_request(hello, bytes.fromhex(doc["ticket_hash_hex"]), host_id)
    assert opened is not None
    assert opened.fields == doc["request"]["fields"]
    assert opened.nonce_b64 == doc["nonce"]

    host_seed = bytes.fromhex(doc["host"]["seed_hex"])
    host_key = Ed25519PrivateKey.from_private_bytes(host_seed)
    host_pub = raw_pub(host_key)
    identity = HostIdentity(
        public_key=host_pub,
        host_id=host_id,
        host_pubkey_fp=fingerprint(host_pub),
        _key=host_key,
    )
    sealed = pair_edge.seal_response(
        bytes.fromhex(doc["ticket_hash_hex"]),
        identity,
        doc["nonce"],
        doc["response"]["paired"],
    )
    ct, sig = sealed.ct, sealed.sig
    assert ct == doc["response"]["ct"]
    assert sig == doc["response"]["sig"]

    # Independent reference reproduces both frames and verifies the signature.
    ref_hello = build_hello(
        ticket,
        host_id,
        doc["request"]["fields"],
        nonce=nonce,
    )
    assert ref_hello == hello
    ref_ct, ref_sig = seal_response(
        ticket,
        host_id,
        nonce,
        doc["response"]["paired"],
        host_key,
    )
    assert (ref_ct, ref_sig) == (ct, sig)
    response = pair_edge.open_response(
        {"t": "pair.paired", "ct": ct, "sig": sig},
        bytes.fromhex(doc["ticket_hash_hex"]),
        host_id,
        nonce,
        host_pub,
    )
    assert response == doc["response"]["paired"]
    assert (
        open_response(
            {"t": "pair.paired", "ct": ct, "sig": sig},
            ticket,
            host_id,
            nonce,
            host_pub,
        )
        == doc["response"]["paired"]
    )


def test_pair_edge_rejects_tampering_direction_and_wrong_key() -> None:
    from sevn.identity import pair_edge

    doc = load_vectors()
    digest = bytes.fromhex(doc["ticket_hash_hex"])
    host_id = doc["host_id"]
    nonce = unb64u(doc["nonce"])
    fields = doc["request"]["fields"]
    hello = doc["request"]["hello"]

    tampered = bytearray(unb64u(hello["ct"]))
    tampered[-1] ^= 1
    assert pair_edge.open_request({**hello, "ct": b64u(bytes(tampered))}, digest, host_id) is None
    swapped = build_hello(doc["ticket"], host_id, fields, nonce=nonce, direction="response")
    assert pair_edge.open_request(swapped, digest, host_id) is None
    # A different host id derives different keys, so the same pair id cannot match.
    assert pair_edge.open_request(hello, digest, "host_other") is None
    wrong_seed = Ed25519PrivateKey.generate()
    wrong_identity = HostIdentity(
        public_key=raw_pub(wrong_seed),
        host_id=host_id,
        host_pubkey_fp=fingerprint(raw_pub(wrong_seed)),
        _key=wrong_seed,
    )
    sealed = pair_edge.seal_response(
        digest, wrong_identity, doc["nonce"], doc["response"]["paired"]
    )
    ct, sig = sealed.ct, sealed.sig
    with pytest.raises(InvalidSignature):
        pair_edge.open_response(
            {"t": "pair.paired", "ct": ct, "sig": sig},
            digest,
            host_id,
            nonce,
            raw_pub(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(doc["host"]["seed_hex"]))),
        )
    # A non-ASCII pair id is a uniform refusal, not a compare_digest TypeError.
    assert pair_edge.open_request({**hello, "pair_id": "pair-\u00e9"}, digest, host_id) is None
    # Direction swapping explicitly yields the wrong key/AAD when opened as request.
    assert (
        pair_edge.open_request(
            {
                "t": "pair.hello",
                "pair_id": doc["pair_id"],
                "nonce": doc["nonce"],
                "ct": seal_response(
                    doc["ticket"],
                    host_id,
                    nonce,
                    doc["response"]["paired"],
                    Ed25519PrivateKey.from_private_bytes(bytes.fromhex(doc["host"]["seed_hex"])),
                )[0],
            },
            digest,
            host_id,
        )
        is None
    )


async def test_complete_edge_pairs_once_and_returns_sealed_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member", name="Kitchen phone")
        device = new_device()
        fields = _device_fields(device, name="Pixel", platform="android")
        nonce = secrets.token_bytes(32)
        hello = build_hello(started["ticket"], host.hub.identity.host_id, fields, nonce=nonce)
        result = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert result is not None
        parsed = open_response(
            {"t": "pair.paired", "ct": result.ct, "sig": result.sig},
            started["ticket"],
            host.hub.identity.host_id,
            nonce,
            host.hub.identity.public_key,
        )
        assert parsed["t"] == "paired"
        assert parsed["host_id"] == host.hub.identity.host_id
        assert parsed["host_pubkey"] == b64u(host.hub.identity.public_key)
        assert parsed["scope"] == "member"
        assert parsed["device_id"].startswith("dev_")
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1
        tickets = _rows(tmp_path / "sevn.db", "pairing_tickets")
        assert all(row[-2] is not None for row in tickets)  # used_at set
        # Replaying the same hello refuses; both calls look the same to the edge.
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None
        # The edge path only needs the stored ticket digest, never the ticket itself.
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None


async def test_complete_edge_refuses_tampered_expired_used_and_short_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        host_id = host.hub.identity.host_id
        device = new_device()
        fields = _device_fields(device)
        nonce = secrets.token_bytes(32)
        good = build_hello(started["ticket"], host_id, fields, nonce=nonce)
        # A malformed non-ASCII pair id is a uniform refusal and does not spend the ticket.
        assert (
            await pairing.complete_edge(
                {**good, "pair_id": "pair-\u00e9"}, identity=host.hub.identity
            )
            is None
        )
        # Tampered ciphertext.
        tampered = bytearray(unb64u(good["ct"]))
        tampered[0] ^= 1
        assert (
            await pairing.complete_edge(
                {**good, "ct": b64u(bytes(tampered))}, identity=host.hub.identity
            )
            is None
        )
        # Swapped direction key.
        swapped = build_hello(started["ticket"], host_id, fields, nonce=nonce, direction="response")
        assert await pairing.complete_edge(swapped, identity=host.hub.identity) is None
        # Unknown pair id (including a short code used as if it were a full ticket).
        short = build_hello(started["short_code"], host_id, fields)
        assert await pairing.complete_edge(short, identity=host.hub.identity) is None
        unknown = build_hello(secrets.token_urlsafe(32), host_id, fields)
        assert await pairing.complete_edge(unknown, identity=host.hub.identity) is None
        # Unknown pair ids count for nothing against the short-code limits.
        direct = new_device()
        paired = await pairing.complete(
            pairing.PairComplete.model_validate(complete_frame(started["short_code"], direct)),
            identity=host.hub.identity,
        )
        assert paired.device_id.startswith("dev_")
        # Used ticket cannot be paired again over the edge.
        fresh = await start_pairing(owner)
        real_nonce = secrets.token_bytes(32)
        hello = build_hello(fresh["ticket"], host_id, fields, nonce=real_nonce)
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is not None
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None
        # Expired ticket.
        expired = await start_pairing(owner)
        base = datetime.now(UTC)
        monkeypatch.setattr(pairing, "utcnow", lambda: base + timedelta(minutes=11))
        expired_hello = build_hello(expired["ticket"], host_id, fields)
        assert await pairing.complete_edge(expired_hello, identity=host.hub.identity) is None
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 2


async def test_two_devices_racing_for_one_edge_ticket_only_one_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        host_id = host.hub.identity.host_id
        first = build_hello(started["ticket"], host_id, _device_fields(new_device()))
        second = build_hello(started["ticket"], host_id, _device_fields(new_device()))
        results = await asyncio.gather(
            pairing.complete_edge(first, identity=host.hub.identity),
            pairing.complete_edge(second, identity=host.hub.identity),
        )
        assert sum(result is not None for result in results) == 1
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1


async def test_rollback_edge_removes_device_and_frees_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        device = new_device()
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            _device_fields(device),
            nonce=secrets.token_bytes(32),
        )
        result = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert result is not None
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1
        assert await pairing.rollback_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )
        assert _rows(tmp_path / "sevn.db", "devices") == []
        assert all(row[-2] is None for row in _rows(tmp_path / "sevn.db", "pairing_tickets"))
        # The ticket can be paired again after a rolled-back delivery.
        replay = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert replay is not None
        assert replay.paired.device_id != result.paired.device_id
        # Rolling back the same rows again is a no-op.
        assert not await pairing.rollback_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )


async def test_pending_edge_marker_survives_for_confirm_or_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            _device_fields(new_device()),
            nonce=secrets.token_bytes(32),
        )
        result = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert result is not None
        assert await pairing.confirm_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 0
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1
        assert _rows(tmp_path / "sevn.db", "pairing_tickets")[0][-2] is not None
        # An unconfirmed complete_edge marker is rolled back on recovery.
        second = await start_pairing(owner)
        hello2 = build_hello(
            second["ticket"],
            host.hub.identity.host_id,
            _device_fields(new_device()),
            nonce=secrets.token_bytes(32),
        )
        result2 = await pairing.complete_edge(hello2, identity=host.hub.identity)
        assert result2 is not None
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 1
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1
        tickets = _rows(tmp_path / "sevn.db", "pairing_tickets")
        assert sum(row[-2] is None for row in tickets) == 1
        replay = await pairing.complete_edge(hello2, identity=host.hub.identity)
        assert replay is not None
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 2


async def test_edged_paired_device_can_auth_then_revocation_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import devices as device_service
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="read_only")
        device = new_device()
        host_id = host.hub.identity.host_id
        nonce = secrets.token_bytes(32)
        result = await pairing.complete_edge(
            build_hello(started["ticket"], host_id, _device_fields(device), nonce=nonce),
            identity=host.hub.identity,
        )
        assert result is not None
        parsed = open_response(
            {"t": "pair.paired", "ct": result.ct, "sig": result.sig},
            started["ticket"],
            host_id,
            nonce,
            host.hub.identity.public_key,
        )
        device.id = parsed["device_id"]
        assert await device_service.live_device(device.id) is not None
        await device_service.revoke(device.id, allow_last_owner=True)
        assert await device_service.live_device(device.id) is None
        # A revoked edge-paired device cannot open peer signalling or presence.
        ts = 1_900_000_000
        env_nonce = b64u(secrets.token_bytes(16))
        from sevn.identity import handshake

        sig = b64u(device.key.sign(handshake.peer_hello_message(host_id, device.id, ts, env_nonce)))
        from sevn.transports import edge

        assert (
            await edge.verify_peer_hello(
                host_id,
                {"device_id": device.id, "ts": ts, "nonce": env_nonce, "sig": sig},
                now=ts,
            )
            is False
        )


def test_pair_edge_vectors_script_reproduces_file() -> None:
    from support.repo import repo_root

    script = repo_root() / "scripts" / "gen_vectors.py"
    spec = importlib.util.spec_from_file_location("sevn_gen_vectors_pair", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.render_pair_vectors() == (
        repo_root() / "contracts" / "vectors" / "pair_edge.json"
    ).read_text("utf-8")
