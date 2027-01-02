"""Plan 0080 W1.6 — push envelope v1, reference decoder and the edge canary variant."""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from support.canary import canary

PLAINTEXT: dict[str, Any] = {
    "bot_id": "bot_1",
    "agent_id": "agent_1",
    "title": "Builder",
    "body": "The build finished.",
    "seq": 42,
}


def _x25519_keypair() -> tuple[bytes, bytes]:
    private = X25519PrivateKey.generate()
    raw_private = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    raw_public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return raw_private, raw_public


def test_push_envelope_v1_fields_and_exp() -> None:
    from sevn.identity import push_keys

    store: dict[str, str] = {}

    class _Store:
        def get(self, name: str) -> str:
            from sevn.secrets.errors import SecretNotFound

            if name not in store:
                raise SecretNotFound(name)
            return store[name]

        def set(self, name: str, value: str) -> None:
            store[name] = value

    host_key = push_keys.load_or_create_push(_Store())
    device_sk, device_pk = _x25519_keypair()
    nonce = bytes(range(24))
    envelope = push_keys.build_envelope(
        host_key,
        device_pk,
        kid="dev_phone",
        plaintext=PLAINTEXT,
        ts=1_800_000_000,
        nonce=nonce,
    )
    assert set(envelope) == {"v", "kid", "ts", "exp", "n", "ct"}
    assert envelope["v"] == 1
    assert envelope["kid"] == "dev_phone"
    assert envelope["ts"] == 1_800_000_000
    assert 1_800_000_000 < int(envelope["exp"]) <= 1_800_000_000 + 3600
    assert isinstance(envelope["n"], str) and isinstance(envelope["ct"], str)
    # The box ciphertext carries sealed metadata + plaintext and a 16-byte Poly1305 tag.
    plaintext_bytes = json.dumps(PLAINTEXT, separators=(",", ":")).encode()
    assert len(push_keys.unb64u(str(envelope["ct"]))) > len(plaintext_bytes) + 16
    assert "The build finished" not in json.dumps(envelope)
    # The reference decoder opens it and returns the plaintext and ts.
    opened, ts = push_keys.open_envelope(
        device_sk,
        envelope,
        host_pubkey_x25519=host_key.public_key,
        kid="dev_phone",
        now=1_800_000_001,
    )
    assert opened == PLAINTEXT
    assert ts == 1_800_000_000
    # Independent X25519 key: a different device cannot open it.
    other_sk, _other_pk = _x25519_keypair()
    with pytest.raises(push_keys.EnvelopeError):
        push_keys.open_envelope(
            other_sk,
            envelope,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=1_800_000_001,
        )
    # Wrong kid is refused before/after opening.
    with pytest.raises(push_keys.EnvelopeError):
        push_keys.open_envelope(
            device_sk,
            envelope,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_other",
            now=1_800_000_001,
        )


def test_envelope_rejects_expired_and_replayed_ts() -> None:
    from sevn.identity import push_keys

    store: dict[str, str] = {}

    class _Store:
        def get(self, name: str) -> str:
            from sevn.secrets.errors import SecretNotFound

            if name not in store:
                raise SecretNotFound(name)
            return store[name]

        def set(self, name: str, value: str) -> None:
            store[name] = value

    host_key = push_keys.load_or_create_push(_Store())
    device_sk, device_pk = _x25519_keypair()
    ts = 1_800_000_000
    envelope = push_keys.build_envelope(
        host_key, device_pk, kid="dev_phone", plaintext=PLAINTEXT, ts=ts
    )
    expired = push_keys.build_envelope(
        host_key,
        device_pk,
        kid="dev_phone",
        plaintext=PLAINTEXT,
        ts=ts,
        ttl=60,
    )
    with pytest.raises(push_keys.EnvelopeError, match="expired envelope"):
        push_keys.open_envelope(
            device_sk,
            expired,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 61,
            last_ts=0,
        )
    seen_nonces: set[bytes] = set()
    opened, opened_ts = push_keys.open_envelope(
        device_sk,
        envelope,
        host_pubkey_x25519=host_key.public_key,
        kid="dev_phone",
        now=ts + 10,
        seen_nonces=seen_nonces,
    )
    assert opened == PLAINTEXT and opened_ts == ts
    with pytest.raises(push_keys.EnvelopeError, match="replayed envelope"):
        push_keys.open_envelope(
            device_sk,
            envelope,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            seen_nonces=seen_nonces,
        )
    with pytest.raises(push_keys.EnvelopeError, match="replayed envelope"):
        push_keys.open_envelope(
            device_sk,
            envelope,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            last_ts=ts + 5,
        )
    # A distinct notification in the same second has a different nonce and is accepted.
    same_second = push_keys.build_envelope(
        host_key,
        device_pk,
        kid="dev_phone",
        plaintext={**PLAINTEXT, "seq": 43},
        ts=ts,
    )
    same_opened, same_ts = push_keys.open_envelope(
        device_sk,
        same_second,
        host_pubkey_x25519=host_key.public_key,
        kid="dev_phone",
        now=ts + 10,
        last_ts=ts,
        seen_nonces=seen_nonces,
    )
    assert same_opened["seq"] == 43 and same_ts == ts

    tampered = dict(envelope)
    ct = push_keys.unb64u(str(tampered["ct"]))
    tampered["ct"] = push_keys.b64u(bytes([ct[0] ^ 0x01]) + ct[1:])
    with pytest.raises(push_keys.EnvelopeError, match="bad envelope"):
        push_keys.open_envelope(
            device_sk,
            tampered,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            last_ts=0,
        )
    # Rewriting unauthenticated outer metadata cannot make an old envelope fresh.
    for tampered_envelope in (
        {**envelope, "ts": ts - 100, "exp": ts},
        {**envelope, "exp": ts + 120},
        {**envelope, "kid": "dev_other"},
        {**envelope, "n": push_keys.b64u(b"x" * 24)},
    ):
        with pytest.raises(push_keys.EnvelopeError, match="bad envelope"):
            push_keys.open_envelope(
                device_sk,
                tampered_envelope,
                host_pubkey_x25519=host_key.public_key,
                kid="dev_phone",
                now=ts + 10,
            )
    wrong_version = {**envelope, "v": 2}
    with pytest.raises(push_keys.EnvelopeError, match="bad envelope"):
        push_keys.open_envelope(
            device_sk,
            wrong_version,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            last_ts=0,
        )
    too_long = {**envelope, "exp": ts + 3601}
    with pytest.raises(push_keys.EnvelopeError, match="bad envelope"):
        push_keys.open_envelope(
            device_sk,
            too_long,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            last_ts=0,
        )


async def test_push_plaintext_absent_from_edge_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.api import push as push_api
    from sevn.config import Settings
    from sevn.identity import load_or_create, push_keys
    from sevn.paths import Paths
    from sevn.secrets.backends import open_backend

    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    monkeypatch.setenv("SEVN_SECRETS__BACKEND", "age-file")
    (tmp_path / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n[edge]\nurl = "https://edge.example"\n',
        encoding="utf-8",
    )
    with canary() as probe:
        backend = open_backend(Settings.load(), Paths.from_env())
        identity = load_or_create(backend)
        host_key = push_keys.load_or_create_push(backend)
        device_sk, device_pk = _x25519_keypair()
        secret_text = probe.value
        push_token = secrets.token_urlsafe(16)
        delivery = push_api.build_delivery(
            identity=identity,
            host_key=host_key,
            edge_url="https://edge.example",
            device_id="dev_phone",
            device_pubkey_x25519=push_keys.b64u(device_pk),
            apns_token=push_token,
            plaintext={
                "bot_id": "bot_1",
                "agent_id": "agent_1",
                "title": "Builder",
                "body": secret_text,
                "seq": 7,
            },
            now=1_800_000_000,
        )
        request_text = json.dumps(
            {"url": delivery.url, "headers": delivery.headers, "body": delivery.body.decode()}
        )
        probe.note_edge_request(request_text)
        probe.assert_absent(probe.value)
        # No plaintext on the wire or in headers.
        assert secret_text not in request_text
        # The envelope is ciphertext a device key can open, not plaintext on the wire.
        body = json.loads(delivery.body)
        assert body["envelope"]["v"] == 1
        opened, _ts = push_keys.open_envelope(
            device_sk,
            body["envelope"],
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=1_800_000_001,
        )
        assert opened["body"] == secret_text


def test_live_activity_payload_has_only_non_sensitive_fields() -> None:
    from sevn.api import push as push_api

    envelope: dict[str, Any] = {
        "v": 1,
        "kid": "dev_phone",
        "ts": 1,
        "exp": 3601,
        "n": "n",
        "ct": "ct",
    }
    sensitive_body = secrets.token_urlsafe(24)
    payload = push_api.live_activity_payload(
        envelope,
        {
            "running_count": 2,
            "bot_name": "Builder",
            "status": "running",
        },
    )
    encoded = json.dumps(payload)
    assert sensitive_body not in encoded
    state = payload["aps"]["content-state"]
    assert state == {"running_count": 2, "bot_name": "Builder", "status": "running"}
    assert payload["sevn"] == envelope
    # A field outside the non-sensitive allowlist fails closed and is never copied.
    for leaky in (
        {"running_count": 2, "body": sensitive_body},
        {"bot_name": "Builder", "title": "Private title"},
        {"status": "running", "text": "hello from the user"},
    ):
        with pytest.raises(ValueError):
            push_api.live_activity_payload(envelope, leaky)
    with pytest.raises(ValueError):
        push_api.live_activity_payload(envelope, {"running_count": True})
    with pytest.raises(ValueError):
        push_api.live_activity_payload(envelope, {})


async def test_turn_notification_dispatches_sealed_push_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sevn import notify
    from sevn.api import push as push_api
    from sevn.identity import push_keys
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        device_sk, device_pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys.b64u(device_pk)
        paired = await complete(host, frame)
        device_id = paired.device_id
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        real_dispatch = notify.dispatch_notifications

        async def dispatch_with_mock_edge(hub: Any, **kwargs: Any) -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await real_dispatch(hub, client=client, **kwargs)

        monkeypatch.setattr(notify, "dispatch_notifications", dispatch_with_mock_edge)

        async def judge(_body: str) -> Literal["normal"]:
            return "normal"

        await notify.publish_turn_notification(
            host.hub,
            bot_id="bot_1",
            agent_id="agent_1",
            title="Builder",
            body="The build finished.",
            enabled=True,
            silent=False,
            judge=judge,
        )
        await notify.flush_push_dispatches()
        # Web/Linux pairing creates a token-less registration; nothing is sent to the edge.
        assert seen == []
        push_token = secrets.token_urlsafe(16)
        await push_api.register(device_id, token=push_token, platform="ios")
        await notify.publish_turn_notification(
            host.hub,
            bot_id="bot_1",
            agent_id="agent_1",
            title="Builder",
            body="The build finished.",
            enabled=True,
            silent=False,
            judge=judge,
        )
        await notify.flush_push_dispatches()
        assert len(seen) == 1
        request = seen[0]
        assert str(request.url) == "https://edge.example/v1/push"
        assert request.headers["x-sevn-host"] == host.hub.identity.host_id
        assert request.headers["x-sevn-ts"]
        assert request.headers["x-sevn-sig"]
        payload = json.loads(request.content)
        assert payload["device_id"] == device_id
        assert payload["token"] == push_token
        assert "The build finished" not in request.content.decode()
        host_key = push_api.push_key_from_settings()
        opened, _ts = push_keys.open_envelope(
            device_sk,
            payload["envelope"],
            host_pubkey_x25519=host_key.public_key,
            kid=device_id,
            now=int(payload["envelope"]["ts"]) + 1,
        )
        assert opened == {
            "bot_id": "bot_1",
            "agent_id": "agent_1",
            "title": "Builder",
            "body": "The build finished.",
            "seq": opened["seq"],
        }
        assert isinstance(opened["seq"], int) and opened["seq"] > 0


async def test_low_order_x25519_keys_rejected_at_pairing_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.api import push as push_api
    from sevn.identity import push_keys
    from sevn.identity.pairing import PairingError
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    low_order = push_keys.b64u(bytes(32))
    async with memory_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        frame = complete_frame(started["ticket"], new_device())
        frame["device_pubkey_x25519"] = low_order
        with pytest.raises(PairingError) as pairing_exc:
            await complete(host, frame)
        assert pairing_exc.value.code == "invalid_params"

        started2 = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, device_pk = _x25519_keypair()
        frame2 = complete_frame(started2["ticket"], device)
        frame2["device_pubkey_x25519"] = push_keys.b64u(device_pk)
        paired = await complete(host, frame2)
        with pytest.raises(push_api.PushError) as register_exc:
            await push_api.register(paired.device_id, pubkey_x25519=low_order)
        assert register_exc.value.code == "invalid_params"
        with pytest.raises(ValueError, match="low-order"):
            push_keys.validate_public_key(bytes(32))


async def test_dispatch_isolates_bad_recipient_and_skips_tokenless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sevn import notify
    from sevn.api import push as push_api
    from sevn.domain.session import open_session
    from sevn.identity import push_keys
    from sevn.store.models import PushRegistration
    from sqlalchemy import update
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)

        async def pair_x25519(token: str | None) -> str:
            started = await start_pairing(owner, scope="member")
            device = new_device()
            _sk, pk = _x25519_keypair()
            frame = complete_frame(started["ticket"], device)
            frame["device_pubkey_x25519"] = push_keys.b64u(pk)
            paired = await complete(host, frame)
            if token is not None:
                await push_api.register(paired.device_id, token=token, platform="ios")
            return paired.device_id

        tokenless_id = await pair_x25519(None)
        bad_token = secrets.token_urlsafe(16)
        good_token = secrets.token_urlsafe(16)
        bad_id = await pair_x25519(bad_token)
        good_id = await pair_x25519(good_token)
        async with open_session() as session:
            await session.execute(
                update(PushRegistration)
                .where(PushRegistration.device_id == bad_id)
                .values(pubkey_x25519=push_keys.b64u(bytes(32)))
            )
            await session.commit()

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        real_dispatch = notify.dispatch_notifications

        async def dispatch_with_mock_edge(hub: Any, **kwargs: Any) -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await real_dispatch(hub, client=client, **kwargs)

        monkeypatch.setattr(notify, "dispatch_notifications", dispatch_with_mock_edge)

        async def judge(_body: str) -> Literal["normal"]:
            return "normal"

        await notify.publish_turn_notification(
            host.hub,
            bot_id="bot_1",
            agent_id="agent_1",
            title="Builder",
            body="The build finished.",
            enabled=True,
            silent=False,
            judge=judge,
        )
        await notify.flush_push_dispatches()
        assert len(seen) == 1
        payload = json.loads(seen[0].content)
        assert payload["device_id"] == good_id
        assert payload["token"] == good_token
        assert tokenless_id not in {json.loads(item.content)["device_id"] for item in seen}


def test_push_key_creation_is_serialized_under_concurrency() -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from sevn.identity import push_keys
    from sevn.secrets.errors import SecretNotFound

    store: dict[str, str] = {}
    guard = threading.Lock()

    class _Store:
        def get(self, name: str) -> str:
            with guard:
                if name not in store:
                    raise SecretNotFound(name)
                return store[name]

        def set(self, name: str, value: str) -> None:
            time.sleep(0.02)
            with guard:
                store[name] = value

    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = list(pool.map(lambda _index: push_keys.load_or_create_push(_Store()), range(8)))
    assert len({key.public_key for key in keys}) == 1
    assert len(store) == 1


# --- Plan 0090 W3: subscriptions per device, Live Activities and migration ----------------

DEVICE_SCOPES = {"member"}


def _remote_session(host: Any, *, device_id: str, scope: str = "member") -> Any:
    from sevn.protocol.session import Session

    return Session.for_test(scope=scope, loopback=False, hub=host.hub, device_id=device_id)


async def _dispatch(session: Any, method: str, params: dict[str, Any]) -> Any:
    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch

    return await dispatch(session, Req(t="req", id="1", m=method, p=params))


async def test_push_register_per_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each paired device registers its own APNs token and the host sends each its own."""
    import httpx
    from sevn.api import push as push_api
    from sevn.domain.session import open_session
    from sevn.identity import push_keys
    from sevn.store.models import PushRegistration
    from sqlalchemy import select
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)

        async def pair_device_with_x25519() -> tuple[str, bytes]:
            started = await start_pairing(owner, scope="member")
            device = new_device()
            sk, pk = _x25519_keypair()
            frame = complete_frame(started["ticket"], device)
            frame["device_pubkey_x25519"] = push_keys.b64u(pk)
            paired = await complete(host, frame)
            return paired.device_id, sk

        device_a, _ = await pair_device_with_x25519()
        device_b, _ = await pair_device_with_x25519()
        token_a = secrets.token_urlsafe(16)
        token_b = secrets.token_urlsafe(16)
        session_a = _remote_session(host, device_id=device_a)
        session_b = _remote_session(host, device_id=device_b)
        res_a = await _dispatch(
            session_a,
            "push.register",
            {"token": token_a, "platform": "ios", "op_id": "op_a"},
        )
        res_b = await _dispatch(
            session_b,
            "push.register",
            {"token": token_b, "platform": "ios", "op_id": "op_b"},
        )
        assert res_a.e is None and res_a.r["device_id"] == device_a, res_a
        assert res_b.e is None and res_b.r["device_id"] == device_b, res_b
        # A device cannot register for another device.
        cross = await _dispatch(
            session_a,
            "push.register_activity",
            {
                "device_id": device_b,
                "activity_token": secrets.token_urlsafe(16),
                "op_id": "op_cross",
            },
        )
        assert cross.e is not None and cross.e.code == "forbidden", cross
        async with open_session() as session:
            rows = list(await session.scalars(select(PushRegistration)))
        by_device = {row.device_id: row for row in rows}
        assert by_device[device_a].token == token_a
        assert by_device[device_b].token == token_b
        # Re-registering updates the same row rather than creating another recipient.
        token_a2 = secrets.token_urlsafe(16)
        res_a2 = await _dispatch(
            session_a,
            "push.register",
            {"token": token_a2, "platform": "ios", "op_id": "op_a2"},
        )
        assert res_a2.e is None
        async with open_session() as session:
            rows = list(await session.scalars(select(PushRegistration)))
        assert len(rows) == 2
        assert next(row for row in rows if row.device_id == device_a).token == token_a2

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered = await push_api.dispatch_notifications(
                host.hub,
                bot_id="bot_1",
                agent_id="agent_1",
                title="Builder",
                body="The build finished.",
                seq=3,
                client=client,
            )
        assert delivered == 2
        payloads = [json.loads(request.content) for request in seen]
        assert {payload["device_id"] for payload in payloads} == {device_a, device_b}
        tokens = {payload["device_id"]: payload["token"] for payload in payloads}
        assert tokens[device_a] == token_a2
        assert tokens[device_b] == token_b
        for request in seen:
            assert b"The build finished" not in request.content


async def test_silent_runs_never_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn import notify
    from support.memory import memory_host
    from support.pairing import complete, complete_frame, new_device, owner_client, start_pairing

    seen: list[str] = []

    async def fail_dispatch(*_args: Any, **_kwargs: Any) -> int:
        seen.append("dispatched")
        return 1

    monkeypatch.setattr(notify, "dispatch_notifications", fail_dispatch)
    async with memory_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        paired = await complete(host, complete_frame(started["ticket"], new_device()))

        async def silent(_body: str) -> Literal["silent"]:
            return "silent"

        # The judge says silent: no notification event and no delivery.
        await notify.publish_turn_notification(
            host.hub,
            bot_id="bot_1",
            agent_id="agent_1",
            title="Builder",
            body="Nothing to report.",
            enabled=True,
            silent=False,
            judge=silent,
        )
        await notify.flush_push_dispatches()

        # An explicitly silent run never pushes, even if the judge would rate it urgent.
        async def urgent(_body: str) -> Literal["urgent"]:
            return "urgent"

        await notify.publish_turn_notification(
            host.hub,
            bot_id="bot_1",
            agent_id="agent_1",
            title="Builder",
            body="Quiet run.",
            enabled=True,
            silent=True,
            judge=urgent,
        )
        await notify.flush_push_dispatches()
        # A failed routine is the one silent result that still notifies.
        assert paired.device_id
        assert seen == []


async def test_notify_via_edge_sealed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A normal notification is sealed per device and POSTed to the edge (D4, D7)."""
    import httpx
    from sevn import notify
    from sevn.api import push as push_api
    from sevn.identity import push_keys
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        device_sk, device_pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys.b64u(device_pk)
        paired = await complete(host, frame)
        token = secrets.token_urlsafe(16)
        await push_api.register(paired.device_id, token=token, platform="ios")
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        real_dispatch = notify.dispatch_notifications

        async def dispatch_with_mock_edge(hub: Any, **kwargs: Any) -> int:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await real_dispatch(hub, client=client, **kwargs)

        monkeypatch.setattr(notify, "dispatch_notifications", dispatch_with_mock_edge)

        async def normal(_body: str) -> Literal["normal"]:
            return "normal"

        with canary() as probe:
            secret_text = probe.value
            await notify.publish_turn_notification(
                host.hub,
                bot_id="bot_1",
                agent_id="agent_1",
                title="Builder",
                body=f"The build finished: {secret_text}",
                enabled=True,
                silent=False,
                judge=normal,
            )
            await notify.flush_push_dispatches()
            for request in seen:
                probe.note_edge_request(
                    json.dumps(
                        {
                            "url": str(request.url),
                            "headers": dict(request.headers),
                            "body": request.content.decode(),
                        }
                    )
                )
            probe.assert_absent(probe.value)
        assert len(seen) == 1
        payload = json.loads(seen[0].content)
        assert payload["device_id"] == paired.device_id
        assert payload["token"] == token
        assert secret_text not in seen[0].content.decode()
        opened, _ts = push_keys.open_envelope(
            device_sk,
            payload["envelope"],
            host_pubkey_x25519=push_api.push_key_from_settings().public_key,
            kid=paired.device_id,
            now=int(payload["envelope"]["ts"]) + 1,
        )
        assert opened["body"].startswith("The build finished")
        assert secret_text not in opened["body"]
        assert opened["seq"] > 0


async def test_live_activity_registration_and_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: activity tokens register per device and updates carry only non-sensitive state."""
    import httpx
    from sevn.api import push as push_api
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys_b64(pk)
        paired = await complete(host, frame)
        activity_token = secrets.token_urlsafe(16)
        session = _remote_session(host, device_id=paired.device_id)
        res = await _dispatch(
            session,
            "push.register_activity",
            {
                "device_id": paired.device_id,
                "activity_token": activity_token,
                "op_id": "op_act",
            },
        )
        assert res.e is None and res.r["registered"] is True, res
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        secret = secrets.token_urlsafe(24)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered = await push_api.dispatch_live_activity(
                host.hub,
                device_id=paired.device_id,
                event="end",
                state={
                    "running_count": 0,
                    "bot_name": "Builder",
                    "status": "idle",
                },
                client=client,
            )
        assert delivered == 1
        request = seen[0]
        assert str(request.url) == "https://edge.example/v1/push"
        assert request.headers["x-sevn-host"] == host.hub.identity.host_id
        body = json.loads(request.content)
        assert body["kind"] == "activity"
        assert body["token"] == activity_token
        assert body["activity"]["event"] == "end"
        assert body["activity"]["priority"] == 10
        assert body["activity"]["content_state"] == {
            "running_count": 0,
            "bot_name": "Builder",
            "status": "idle",
        }
        assert secret not in request.content.decode()
        # Loose message text can never enter content-state through the helper either.
        with pytest.raises(ValueError):
            push_api.build_activity_delivery(
                identity=host.hub.identity,
                host_key=push_api.push_key_from_settings(),
                edge_url="https://edge.example",
                device_id=paired.device_id,
                device_pubkey_x25519=push_keys_b64(pk),
                activity_token=activity_token,
                event="update",
                state={"running_count": 1, "text": secret},
            )
        # Ending the activity clears the device's activity token.
        from sevn.domain.session import open_session
        from sevn.store.models import PushRegistration
        from sqlalchemy import select

        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None and row.activity_token is None


async def test_live_activity_updates_are_rate_limited_and_410_clears_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sevn.api import push as push_api
    from sevn.domain.session import open_session
    from sevn.store.models import PushRegistration
    from sqlalchemy import select
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys_b64(pk)
        paired = await complete(host, frame)
        activity_token = secrets.token_urlsafe(16)
        session = _remote_session(host, device_id=paired.device_id)
        registered = await _dispatch(
            session,
            "push.register_activity",
            {
                "device_id": paired.device_id,
                "activity_token": activity_token,
                "op_id": "op_act_throttle",
            },
        )
        assert registered.e is None, registered
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        state = {"running_count": 1, "bot_name": "Builder", "status": "running"}
        now = 1000.0
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="update",
                    state=state,
                    client=client,
                    now=now,
                )
                == 1
            )
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="update",
                    state=state,
                    client=client,
                    now=now + 0.5,
                )
                == 0
            )
            assert len(seen) == 1, "updates inside the rate limit window are coalesced"
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="update",
                    state=state,
                    client=client,
                    now=now + 3.0,
                )
                == 1
            )
            assert len(seen) == 2

        # A transient failure on the end push must keep the token for a later retry.
        failed_end: list[httpx.Request] = []

        def fail_end(request: httpx.Request) -> httpx.Response:
            failed_end.append(request)
            return httpx.Response(503, json={"reason": "edge busy"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_end)) as client:
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="end",
                    state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                    client=client,
                    now=now + 4.0,
                )
                == 0
            )
        assert len(failed_end) == 1
        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None and row.activity_token == activity_token

        # Non-410 APNs-style failures must keep the token: only 410 retires it.
        for code in (400, 404):
            rejected_keep: list[httpx.Request] = []

            def reject_keep(
                request: httpx.Request,
                status: int = code,
                seen: list[httpx.Request] = rejected_keep,
            ) -> httpx.Response:
                seen.append(request)
                return httpx.Response(status, json={"reason": "DeviceTokenNotForTopic"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(reject_keep)) as client:
                assert (
                    await push_api.dispatch_live_activity(
                        host.hub,
                        device_id=paired.device_id,
                        event="end",
                        state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                        client=client,
                        now=now + 4.5,
                    )
                    == 0
                )
            assert len(rejected_keep) == 1
            async with open_session() as db:
                row = await db.scalar(
                    select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
                )
                assert row is not None and row.activity_token == activity_token, code

        # A delivered end retires the token.
        delivered_end: list[httpx.Request] = []

        def end_ok(request: httpx.Request) -> httpx.Response:
            delivered_end.append(request)
            return httpx.Response(202, json={"queued": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(end_ok)) as client:
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="end",
                    state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                    client=client,
                    now=now + 5.0,
                )
                == 1
            )
        assert len(delivered_end) == 1
        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None and row.activity_token is None

        # Re-register, then a definitive 410 also retires the token.
        await push_api.register_activity(paired.device_id, activity_token)
        rejected: list[httpx.Request] = []

        def reject(request: httpx.Request) -> httpx.Response:
            rejected.append(request)
            return httpx.Response(410, json={"reason": "unregistered"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            assert (
                await push_api.dispatch_live_activity(
                    host.hub,
                    device_id=paired.device_id,
                    event="update",
                    state=state,
                    client=client,
                    now=now + 10.0,
                )
                == 0
            )
        assert len(rejected) == 1
        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None and row.activity_token is None


async def test_live_activity_dispatch_isolates_device_and_key_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sevn.api import push as push_api
    from sevn.secrets.errors import SecretsBackendError
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)

        async def pair_device() -> tuple[str, bytes]:
            started = await start_pairing(owner, scope="member")
            device = new_device()
            _sk, pk = _x25519_keypair()
            frame = complete_frame(started["ticket"], device)
            frame["device_pubkey_x25519"] = push_keys_b64(pk)
            paired = await complete(host, frame)
            return paired.device_id, pk

        device_a, _ = await pair_device()
        device_b, _ = await pair_device()
        await push_api.register_activity(device_a, secrets.token_urlsafe(16))
        await push_api.register_activity(device_b, secrets.token_urlsafe(16))
        state = {"running_count": 1, "bot_name": "Builder", "status": "running"}
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            device_id = str(payload["device_id"])
            seen.append(device_id)
            if device_id == device_a:
                raise httpx.ConnectError("edge connection failed for first device", request=request)
            return httpx.Response(202, json={"queued": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered = await push_api.dispatch_live_activity_all(
                host.hub,
                event="update",
                state=state,
                client=client,
                now=1_000.0,
            )
        assert delivered == 1, "one device's failure must not stop the remaining devices"
        assert set(seen) == {device_a, device_b}

        for error in (OSError("disk key unavailable"), SecretsBackendError("locked")):
            key_calls = 0

            def fail_key(current: BaseException = error) -> object:
                nonlocal key_calls
                key_calls += 1
                raise current

            monkeypatch.setattr(push_api, "push_key_from_settings", fail_key)
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _request: httpx.Response(202, json={"queued": True})
                )
            ) as client:
                delivered = await push_api.dispatch_live_activity_all(
                    host.hub,
                    event="end",
                    state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                    client=client,
                    now=2_000.0,
                )
            assert delivered == 0
            assert key_calls == 2, "key failure for one device must not stop later devices"


def _live_activity_failure(kind: str) -> BaseException:
    import httpx
    from nacl.exceptions import CryptoError
    from sevn.api.push import PushError
    from sevn.secrets.errors import SecretsBackendError
    from sqlalchemy.exc import SQLAlchemyError

    return {
        "sqlalchemy": SQLAlchemyError("database unavailable"),
        "oserror": OSError("disk unavailable"),
        "httpx": httpx.ConnectError("edge connection failed"),
        "secrets": SecretsBackendError("locked"),
        "push": PushError("invalid_params", "bad push"),
        "value": ValueError("bad live activity state"),
        "crypto": CryptoError("bad envelope"),
    }[kind]


@asynccontextmanager
async def _two_activity_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Any, str, str]]:
    from sevn.api import push as push_api
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)

        async def pair_device() -> str:
            started = await start_pairing(owner, scope="member")
            device = new_device()
            _sk, pk = _x25519_keypair()
            frame = complete_frame(started["ticket"], device)
            frame["device_pubkey_x25519"] = push_keys_b64(pk)
            paired = await complete(host, frame)
            return str(paired.device_id)

        device_a = await pair_device()
        device_b = await pair_device()
        await push_api.register_activity(device_a, secrets.token_urlsafe(16))
        await push_api.register_activity(device_b, secrets.token_urlsafe(16))
        yield host, device_a, device_b


@pytest.mark.parametrize(
    "kind",
    ["sqlalchemy", "oserror", "httpx", "secrets", "push", "value", "crypto"],
)
async def test_live_activity_dispatch_isolates_named_delivery_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    import httpx
    from sevn.api import push as push_api

    async with _two_activity_devices(tmp_path, monkeypatch) as (host, device_a, device_b):
        error = _live_activity_failure(kind)
        real_dispatch = push_api.dispatch_live_activity
        calls: list[str] = []
        sent: list[str] = []

        async def dispatch(hub: Any, *, device_id: str, **kwargs: Any) -> int:
            calls.append(device_id)
            if len(calls) == 1:
                raise error
            return await real_dispatch(hub, device_id=device_id, **kwargs)

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(json.loads(request.content)["device_id"]))
            return httpx.Response(202, json={"queued": True})

        monkeypatch.setattr(push_api, "dispatch_live_activity", dispatch)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered = await push_api.dispatch_live_activity_all(
                host.hub,
                event="end",
                state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                client=client,
                now=2_000.0,
            )
        assert delivered == 1
        assert len(calls) == 2
        assert sent == [calls[1]]
        assert set(calls) == {device_a, device_b}


@pytest.mark.parametrize("kind", ["type", "key", "runtime"])
async def test_live_activity_dispatch_propagates_programming_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    import httpx
    from sevn.api import push as push_api

    errors: dict[str, BaseException] = {
        "type": TypeError("programming error"),
        "key": KeyError("programming error"),
        "runtime": RuntimeError("programming error"),
    }
    async with _two_activity_devices(tmp_path, monkeypatch) as (host, _device_a, _device_b):
        calls: list[str] = []
        sent: list[str] = []

        async def dispatch(_hub: Any, *, device_id: str, **_kwargs: Any) -> int:
            calls.append(device_id)
            raise errors[kind]

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(json.loads(request.content)["device_id"]))
            return httpx.Response(202, json={"queued": True})

        monkeypatch.setattr(push_api, "dispatch_live_activity", dispatch)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(type(errors[kind])):
                await push_api.dispatch_live_activity_all(
                    host.hub,
                    event="end",
                    state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                    client=client,
                    now=2_000.0,
                )
        assert len(calls) == 1
        assert sent == []


async def test_live_activity_dispatch_propagates_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import httpx
    from sevn.api import push as push_api

    async with _two_activity_devices(tmp_path, monkeypatch) as (host, _device_a, _device_b):
        calls: list[str] = []
        sent: list[str] = []

        async def dispatch(_hub: Any, *, device_id: str, **_kwargs: Any) -> int:
            calls.append(device_id)
            raise asyncio.CancelledError

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(str(json.loads(request.content)["device_id"]))
            return httpx.Response(202, json={"queued": True})

        monkeypatch.setattr(push_api, "dispatch_live_activity", dispatch)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(asyncio.CancelledError):
                await push_api.dispatch_live_activity_all(
                    host.hub,
                    event="end",
                    state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
                    client=client,
                    now=2_000.0,
                )
        assert len(calls) == 1
        assert sent == []


async def test_notification_dispatch_does_not_clear_token_on_400_or_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sevn.api import push as push_api
    from sevn.domain.session import open_session
    from sevn.identity import push_keys
    from sevn.store.models import PushRegistration
    from sqlalchemy import select
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys.b64u(pk)
        paired = await complete(host, frame)
        token = secrets.token_urlsafe(16)
        await push_api.register(paired.device_id, token=token, platform="ios")
        for status in (400, 404):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _request, code=status: httpx.Response(
                        code, json={"reason": "DeviceTokenNotForTopic"}
                    )
                )
            ) as client:
                delivered = await push_api.dispatch_notifications(
                    host.hub,
                    bot_id="bot_1",
                    agent_id="agent_1",
                    title="Builder",
                    body="The build finished.",
                    seq=1,
                    client=client,
                )
            assert delivered == 0
            async with open_session() as db:
                row = await db.scalar(
                    select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
                )
                assert row is not None and row.token == token, status


def push_keys_b64(data: bytes) -> str:
    from sevn.identity import push_keys

    return push_keys.b64u(data)


def test_upgrade_from_previous_head_keeps_push_rows(tmp_path: Path) -> None:
    """K-MIG: a database at 0022 with a push registration upgrades to 0023 intact."""
    import sqlite3

    from alembic import command
    from sevn.store.db import _alembic_config
    from support.migrations import down_revision_of, revision_ending, script_head

    activity_revision = revision_ending("_push_activity")
    db = tmp_path / "sevn.db"
    cfg = _alembic_config()
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, down_revision_of(activity_revision))
    stamp = "2026-12-01 09:00:00.000000+00:00"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO devices (id, name, platform, pubkey_ed25519, scope, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("dev_old", "Phone", "ios", "pk", "member", stamp),
        )
        connection.execute(
            "INSERT INTO push_registrations"
            " (id, device_id, pubkey_x25519, token, platform, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("push_old", "dev_old", "x", "token_old", "ios", stamp, stamp),
        )
    command.upgrade(cfg, "head")
    with sqlite3.connect(db) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        columns = {row[1] for row in connection.execute("PRAGMA table_info(push_registrations)")}
        row = connection.execute(
            "SELECT id, device_id, token, activity_token FROM push_registrations"
        ).fetchall()
    assert version == [(script_head(),)]
    assert "activity_token" in columns
    assert row == [("push_old", "dev_old", "token_old", None)]


async def test_live_activity_dispatch_through_real_turn_and_token_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: a real turn starts/ends Live Activity pushes, and the end clears the token."""
    import httpx
    from fakes.models import function_model
    from sevn import notify
    from sevn.api import push as push_api
    from sevn.domain.agents import AgentService
    from sevn.domain.session import open_session
    from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime
    from sevn.runtime.turn import TurnRunner
    from sevn.store.models import PushRegistration
    from sqlalchemy import select
    from support.chat import insert_job
    from support.memory import memory_host
    from support.pairing import (
        call,
        complete,
        complete_frame,
        new_device,
        op_id,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys_b64(pk)
        paired = await complete(host, frame)
        activity_token = secrets.token_urlsafe(16)
        session = _remote_session(host, device_id=paired.device_id)
        registered = await _dispatch(
            session,
            "push.register_activity",
            {
                "device_id": paired.device_id,
                "activity_token": activity_token,
                "op_id": "op_act_turn",
            },
        )
        assert registered.e is None, registered
        created = await call(owner, "bots.create", {"name": "Builder", "op_id": op_id()})
        assert "r" in created, created
        bot = created["r"]
        agent = await AgentService().spawn(bot_id=bot["id"])
        job_id = await insert_job(
            tmp_path,
            bot_id=bot["id"],
            agent_id=agent.id,
            text="run",
        )
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"queued": True})

        real_async_client = httpx.AsyncClient

        def mock_client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("timeout", None)
            return real_async_client(
                *args,
                transport=httpx.MockTransport(handler),
                timeout=10.0,
                **kwargs,
            )

        monkeypatch.setattr(push_api.httpx, "AsyncClient", mock_client_factory)
        scripted = function_model([{"kind": "text", "text": "done"}])

        class _Watch:
            def open_turn(self, turn_id: str, agent_id: str) -> None:
                pass

            def append(self, turn_id: str, text: str) -> None:
                pass

            def cancelled(self, turn_id: str) -> bool:
                return False

            def forget(self, turn_id: str) -> None:
                pass

        await TurnRunner(host.hub, PydanticAIRuntime(model=scripted), watch=_Watch()).run(job_id)
        await notify.flush_push_dispatches()
        assert seen, "a real turn must produce Live Activity pushes"
        payloads = [json.loads(request.content) for request in seen]
        assert all(payload["kind"] == "activity" for payload in payloads)
        events = [payload["activity"]["event"] for payload in payloads]
        assert events[0] == "update", events
        assert events[-1] == "end", events
        states = [payload["activity"]["content_state"] for payload in payloads]
        assert states[0]["running_count"] >= 1
        assert states[-1] == {
            "running_count": 0,
            "bot_name": "Builder",
            "status": "idle",
        }
        assert all(set(state) <= {"running_count", "bot_name", "status"} for state in states)
        assert all(payload["token"] == activity_token for payload in payloads)
        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None
            assert row.activity_token is None


async def test_live_activity_throttle_sends_trailing_latest_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sevn.api import push as push_api

    monkeypatch.setattr(push_api, "_last_live_activity", {"dev_trail": time.monotonic()})
    monkeypatch.setattr(push_api, "_pending_live_activity", {})
    monkeypatch.setattr(push_api, "_pending_live_activity_tasks", {})
    monkeypatch.setattr(push_api, "LIVE_ACTIVITY_MIN_INTERVAL_S", 0.05)
    monkeypatch.setattr(
        push_api,
        "Settings",
        SimpleNamespace(
            load=lambda: SimpleNamespace(edge=SimpleNamespace(url="https://edge.example"))
        ),
    )
    original = push_api.dispatch_live_activity
    trailing: list[tuple[str, str, dict[str, object], int | None]] = []

    async def fake(
        hub: Any,
        *,
        device_id: str,
        event: str,
        state: dict[str, object],
        priority: int | None = None,
        client: Any = None,
        now: float | None = None,
    ) -> int:
        trailing.append((device_id, event, dict(state), priority))
        return 1

    monkeypatch.setattr(push_api, "dispatch_live_activity", fake)
    state2 = {"running_count": 1, "bot_name": "Builder", "status": "running"}
    state3 = {"running_count": 2, "bot_name": "Builder", "status": "running"}
    assert await original(AsyncMock(), device_id="dev_trail", event="update", state=state2) == 0
    assert await original(AsyncMock(), device_id="dev_trail", event="update", state=state3) == 0
    for _ in range(50):
        if trailing:
            break
        await asyncio.sleep(0.01)
    assert trailing == [("dev_trail", "update", state3, None)]


async def test_live_activity_end_does_not_clear_newer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.api import push as push_api
    from sevn.domain.session import open_session
    from sevn.store.models import PushRegistration
    from sqlalchemy import select
    from support.memory import memory_host
    from support.pairing import (
        complete,
        complete_frame,
        new_device,
        owner_client,
        start_pairing,
    )

    async with memory_host(
        tmp_path,
        monkeypatch,
        config_extra='\n[edge]\nurl = "https://edge.example"\n',
    ) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        _sk, pk = _x25519_keypair()
        frame = complete_frame(started["ticket"], device)
        frame["device_pubkey_x25519"] = push_keys_b64(pk)
        paired = await complete(host, frame)
        old_token = secrets.token_urlsafe(16)
        new_token = secrets.token_urlsafe(16)
        await push_api.register_activity(paired.device_id, old_token)
        sent_tokens: list[str] = []

        async def send_and_rotate(delivery: Any, *, client: Any = None) -> int:
            sent_tokens.append(str(json.loads(delivery.body)["token"]))
            # The phone rotates its Live Activity token while the end push is in flight.
            await push_api.register_activity(paired.device_id, new_token)
            return 202

        monkeypatch.setattr(push_api, "send_delivery", send_and_rotate)
        delivered = await push_api.dispatch_live_activity(
            host.hub,
            device_id=paired.device_id,
            event="end",
            state={"running_count": 0, "bot_name": "Builder", "status": "idle"},
        )
        assert delivered == 1
        assert sent_tokens == [old_token]
        async with open_session() as db:
            row = await db.scalar(
                select(PushRegistration).where(PushRegistration.device_id == paired.device_id)
            )
            assert row is not None and row.activity_token == new_token
