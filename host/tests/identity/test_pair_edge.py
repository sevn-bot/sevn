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
from cryptography.exceptions import InvalidSignature, InvalidTag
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
        "pairing_attempts": "SELECT * FROM pairing_attempts",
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
    request_one = pair_edge.seal_request(ticket, host_id, doc["request"]["fields"])
    request_two = pair_edge.seal_request(ticket, host_id, doc["request"]["fields"])
    assert request_one["nonce"] != request_two["nonce"]
    assert request_one["ct"] != request_two["ct"]

    host_seed = bytes.fromhex(doc["host"]["seed_hex"])
    host_key = Ed25519PrivateKey.from_private_bytes(host_seed)
    host_pub = raw_pub(host_key)
    identity = HostIdentity(
        public_key=host_pub,
        host_id=host_id,
        host_pubkey_fp=fingerprint(host_pub),
        _key=host_key,
    )
    # Production sealing draws a fresh reply nonce on every response.
    sealed = pair_edge.seal_response(
        bytes.fromhex(doc["ticket_hash_hex"]),
        identity,
        doc["nonce"],
        doc["response"]["paired"],
    )
    assert sealed.ct != doc["response"]["ct"]
    assert len(unb64u(sealed.ct)) >= 12 + 16
    sealed_again = pair_edge.seal_response(
        bytes.fromhex(doc["ticket_hash_hex"]),
        identity,
        doc["nonce"],
        doc["response"]["paired"],
    )
    assert unb64u(sealed_again.ct)[:12] != unb64u(sealed.ct)[:12]
    assert (
        pair_edge.open_response(
            {"t": "pair.paired", "ct": sealed.ct, "sig": sealed.sig},
            bytes.fromhex(doc["ticket_hash_hex"]),
            host_id,
            nonce,
            host_pub,
        )
        == doc["response"]["paired"]
    )

    # Independent reference reproduces both frames with the vector's fixed reply nonce.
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
        reply_nonce=bytes.fromhex(doc["response"]["reply_nonce_hex"]),
    )
    assert (ref_ct, ref_sig) == (doc["response"]["ct"], doc["response"]["sig"])
    for opener in (
        pair_edge.open_response(
            {
                "t": "pair.paired",
                "ct": doc["response"]["ct"],
                "sig": doc["response"]["sig"],
            },
            bytes.fromhex(doc["ticket_hash_hex"]),
            host_id,
            nonce,
            host_pub,
        ),
        open_response(
            {
                "t": "pair.paired",
                "ct": doc["response"]["ct"],
                "sig": doc["response"]["sig"],
            },
            ticket,
            host_id,
            nonce,
            host_pub,
        ),
    ):
        assert opener == doc["response"]["paired"]
    # A short response ct is rejected before decryption.
    with pytest.raises(ValueError):
        pair_edge.open_response(
            {"t": "pair.paired", "ct": b64u(b"\x00" * 27), "sig": b64u(b"\x00" * 64)},
            bytes.fromhex(doc["ticket_hash_hex"]),
            host_id,
            nonce,
            host_pub,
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


async def test_edge_pair_reply_nonces_are_fresh_and_replay_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        host_id = host.hub.identity.host_id
        fields = _device_fields(new_device())
        request_nonce = secrets.token_bytes(32)
        hello = build_hello(started["ticket"], host_id, fields, nonce=request_nonce)
        first = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert first is not None
        first_ct = unb64u(first.ct)
        first_reply_nonce = first_ct[:12]
        assert (
            open_response(
                {"t": "pair.paired", "ct": first.ct, "sig": first.sig},
                started["ticket"],
                host_id,
                request_nonce,
                host.hub.identity.public_key,
            )["device_id"]
            == first.paired.device_id
        )
        # The first reply is bound to the exact bytes it was signed over.
        tampered_ct = bytearray(first_ct)
        tampered_ct[0] ^= 1
        with pytest.raises(InvalidTag):
            open_response(
                {"t": "pair.paired", "ct": b64u(bytes(tampered_ct)), "sig": first.sig},
                started["ticket"],
                host_id,
                request_nonce,
                host.hub.identity.public_key,
            )
        tampered_sig = bytearray(unb64u(first.sig))
        tampered_sig[0] ^= 1
        with pytest.raises(InvalidSignature):
            open_response(
                {"t": "pair.paired", "ct": first.ct, "sig": b64u(bytes(tampered_sig))},
                started["ticket"],
                host_id,
                request_nonce,
                host.hub.identity.public_key,
            )
        # Cancel/rollback frees the ticket, but the accepted request nonce is remembered.
        assert await pairing.rollback_edge(
            first.paired.device_id, first.ticket_id, identity=host.hub.identity
        )
        assert _rows(tmp_path / "sevn.db", "devices") == []
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None
        assert _rows(tmp_path / "sevn.db", "devices") == []
        # The bytes after the GCM nonce are not authenticated: changing them is still a replay.
        for index in (12, 31):
            changed = bytearray(request_nonce)
            changed[index] ^= 1
            mutated = {**hello, "nonce": b64u(bytes(changed))}
            assert await pairing.complete_edge(mutated, identity=host.hub.identity) is None
        assert _rows(tmp_path / "sevn.db", "devices") == []
        # The first reply still verifies as the original signed bytes.
        assert (
            open_response(
                {"t": "pair.paired", "ct": first.ct, "sig": first.sig},
                started["ticket"],
                host_id,
                request_nonce,
                host.hub.identity.public_key,
            )["device_id"]
            == first.paired.device_id
        )
        # A genuine retry uses a new request nonce and gets a fresh reply nonce.
        retry_hello = build_hello(started["ticket"], host_id, fields, nonce=secrets.token_bytes(32))
        second = await pairing.complete_edge(retry_hello, identity=host.hub.identity)
        assert second is not None
        second_reply_nonce = unb64u(second.ct)[:12]
        assert second_reply_nonce != first_reply_nonce
        assert (
            open_response(
                {"t": "pair.paired", "ct": second.ct, "sig": second.sig},
                started["ticket"],
                host_id,
                unb64u(retry_hello["nonce"]),
                host.hub.identity.public_key,
            )["device_id"]
            == second.paired.device_id
        )
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1


async def test_accepted_nonce_survives_restart_and_is_cleaned_at_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.identity import pairing

    db = tmp_path / "sevn.db"
    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        host_id = host.hub.identity.host_id
        fields = _device_fields(new_device())
        hello = build_hello(started["ticket"], host_id, fields, nonce=secrets.token_bytes(32))
        result = await pairing.complete_edge(hello, identity=host.hub.identity)
        assert result is not None
        assert await pairing.rollback_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )
        markers = _rows(db, "pairing_attempts")
        assert any(str(row[0]).startswith("edge-nonce:") for row in markers)
        assert not any(str(row[0]).startswith("edge-pending:") for row in markers)
    async with _host(tmp_path, monkeypatch) as host:
        # Restart: replay of the already-accepted hello is still refused.
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None
        retry_hello = build_hello(
            started["ticket"], host.hub.identity.host_id, fields, nonce=secrets.token_bytes(32)
        )
        retry = await pairing.complete_edge(retry_hello, identity=host.hub.identity)
        assert retry is not None
        assert await pairing.confirm_edge(
            retry.paired.device_id, retry.ticket_id, identity=host.hub.identity
        )
        assert not any(
            str(row[0]).startswith("edge-pending:") for row in _rows(db, "pairing_attempts")
        )
        base = datetime.now(UTC)
        monkeypatch.setattr(pairing, "utcnow", lambda: base + timedelta(minutes=11))
        await pairing.start(identity=host.hub.identity, http=Settings().http, scope="member")
        assert not any(
            str(row[0]).startswith(("edge-nonce:", "edge-pending:"))
            for row in _rows(db, "pairing_attempts")
        )


async def test_start_undoes_unconfirmed_pairings_when_the_link_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.identity import pairing
    from sevn.paths import Paths
    from sevn.transports.link import LinkSupervisor

    async with _host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner)
        hello = build_hello(
            started["ticket"], host.hub.identity.host_id, _device_fields(new_device())
        )
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is not None
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 1
        supervisor = LinkSupervisor(paths=Paths.from_env(), hub=host.hub, settings=Settings())
        supervisor.enabled = False
        await supervisor.start()
        assert _rows(tmp_path / "sevn.db", "devices") == []
        assert all(row[-2] is None for row in _rows(tmp_path / "sevn.db", "pairing_tickets"))
        assert supervisor._supervise_task is None


async def test_recovery_keeps_device_that_already_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    db = tmp_path / "sevn.db"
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
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?",
                ("2026-01-01T00:00:00+00:00", result.paired.device_id),
            )
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 0
        assert len(_rows(db, "devices")) == 1
        assert not any(
            str(row[0]).startswith("edge-pending:") for row in _rows(db, "pairing_attempts")
        )
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 0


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
        # A replay of the accepted hello is refused; a genuine retry with a new request
        # nonce can pair again after a rolled-back delivery.
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is None
        retry = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            _device_fields(device),
            nonce=secrets.token_bytes(32),
        )
        replay = await pairing.complete_edge(retry, identity=host.hub.identity)
        assert replay is not None
        assert replay.paired.device_id != result.paired.device_id
        # Rolling back the same rows again is a no-op.
        assert not await pairing.rollback_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )


async def test_rollback_edge_keeps_a_device_that_already_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    db = tmp_path / "sevn.db"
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
        with sqlite3.connect(db) as connection:
            connection.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?",
                ("2026-01-01T00:00:00+00:00", result.paired.device_id),
            )
        # The delivery confirmation was lost, but the device has the response and connected.
        assert not await pairing.rollback_edge(
            result.paired.device_id, result.ticket_id, identity=host.hub.identity
        )
        assert len(_rows(db, "devices")) == 1
        assert _rows(db, "pairing_tickets")[0][-2] is not None
        assert not any(
            str(row[0]).startswith("edge-pending:") for row in _rows(db, "pairing_attempts")
        )


async def test_stale_rollback_does_not_free_a_ticket_used_by_a_newer_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.identity import pairing

    db = tmp_path / "sevn.db"
    async with _host(tmp_path, monkeypatch) as host:
        identity = host.hub.identity
        owner = await owner_client(host)
        started = await start_pairing(owner)

        async def attempt() -> Any:
            hello = build_hello(
                started["ticket"],
                identity.host_id,
                _device_fields(new_device()),
                nonce=secrets.token_bytes(32),
            )
            return await pairing.complete_edge(hello, identity=identity)

        first = await attempt()
        assert first is not None
        assert await pairing.rollback_edge(
            first.paired.device_id, first.ticket_id, identity=identity
        )
        second = await attempt()
        assert second is not None
        assert not await pairing.rollback_edge(
            first.paired.device_id, first.ticket_id, identity=identity
        )
        assert _rows(db, "pairing_tickets")[0][-2] is not None
        assert await attempt() is None, "the ticket still belongs to the second device"
        assert [row[0] for row in _rows(db, "devices")] == [second.paired.device_id]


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
        assert await pairing.complete_edge(hello2, identity=host.hub.identity) is None
        retry_hello = build_hello(
            second["ticket"],
            host.hub.identity.host_id,
            _device_fields(new_device()),
            nonce=secrets.token_bytes(32),
        )
        replay = await pairing.complete_edge(retry_hello, identity=host.hub.identity)
        assert replay is not None
        assert len(_rows(tmp_path / "sevn.db", "devices")) == 2


async def test_pending_edge_marker_outlives_the_attempt_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.frames import PairComplete
    from sevn.identity import pairing

    async with _host(tmp_path, monkeypatch) as host:
        started = await start_pairing(await owner_client(host))
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            _device_fields(new_device()),
            nonce=secrets.token_bytes(32),
        )
        assert await pairing.complete_edge(hello, identity=host.hub.identity) is not None
        later = pairing.utcnow() + timedelta(hours=2)
        monkeypatch.setattr(pairing, "utcnow", lambda: later)
        frame = PairComplete(
            t="pair.complete", ticket=secrets.token_urlsafe(32), **_device_fields(new_device())
        )
        with pytest.raises(pairing.PairingError) as refused:
            await pairing.complete(frame, identity=host.hub.identity)
        assert refused.value.code == "unauthorized"
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 1
        assert _rows(tmp_path / "sevn.db", "devices") == []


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
