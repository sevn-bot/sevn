"""Plan 0080 W1.6 — push envelope v1, reference decoder and the edge canary variant."""

from __future__ import annotations

import json
import secrets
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
