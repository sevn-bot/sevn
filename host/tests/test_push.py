"""Plan 0080 W1.6 — push envelope v1, reference decoder and the edge canary variant."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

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
    # The box ciphertext has a 16-byte Poly1305 tag and carries no plaintext.
    plaintext_bytes = json.dumps(PLAINTEXT, separators=(",", ":")).encode()
    assert len(push_keys.unb64u(str(envelope["ct"]))) == len(plaintext_bytes) + 16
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
    with pytest.raises(push_keys.EnvelopeError, match="replayed envelope"):
        push_keys.open_envelope(
            device_sk,
            envelope,
            host_pubkey_x25519=host_key.public_key,
            kid="dev_phone",
            now=ts + 10,
            last_ts=ts,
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
