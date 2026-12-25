"""Host X25519 push key and the authenticated push envelope v1 (plan 0080 D7).

The host keeps an independent X25519 key (``host/push``) in the secrets backend, or in
``keys/push.key`` (0600) when the backend is the read-only environment backend. An
envelope is ``{"v": 1, "kid": <device_id>, "ts": <unix>, "exp": <unix <= ts+3600>,
"n": <24-byte nonce b64u>, "ct": <crypto_box(...) b64u>}``; the plaintext is UTF-8 JSON
``{bot_id, agent_id, title, body, seq}``. ``crypto_box`` is NaCl XSalsa20-Poly1305 over
X25519 (PyNaCl), matching libsodium-wrappers on the device.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from nacl.bindings import crypto_box, crypto_box_open, crypto_scalarmult
from nacl.exceptions import CryptoError

from sevn.identity.handshake import b64u, unb64u
from sevn.paths import Paths
from sevn.secrets.errors import SecretBackendReadOnly, SecretNotFound
from sevn.secrets.registry import register

__all__ = [
    "ENVELOPE_VERSION",
    "MAX_TTL_S",
    "NONCE_BYTES",
    "EnvelopeError",
    "HostPushKey",
    "build_envelope",
    "generate_x25519",
    "load_or_create_push",
    "open_envelope",
    "public_key_bytes",
    "validate_public_key",
]

ENVELOPE_VERSION = 1
NONCE_BYTES = 24
MAX_TTL_S = 3600
_FUTURE_SKEW_S = 300
_NAME = "host/push"
_LOCAL_FILE = "push.key"


class EnvelopeError(Exception):
    """A push envelope refused by the reference decoder (expired, replayed or malformed)."""


class _SecretStore(Protocol):
    def get(self, name: str) -> str: ...

    def set(self, name: str, value: str) -> None: ...


@dataclass(frozen=True, slots=True)
class HostPushKey:
    """The host's push key pair. The private half is never in ``repr`` or equality."""

    public_key: bytes
    _private: X25519PrivateKey = field(repr=False, compare=False)

    @property
    def public_b64(self) -> str:
        return b64u(self.public_key)

    def private_bytes(self) -> bytes:
        return self._private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )


def generate_x25519() -> tuple[bytes, bytes]:
    """A fresh X25519 key pair as ``(private_raw, public_raw)`` (both 32 bytes)."""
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


def public_key_bytes(private_raw: bytes) -> bytes:
    """The raw X25519 public key for a raw private key (used by tests and the edge)."""
    private = X25519PrivateKey.from_private_bytes(private_raw)
    return private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


_CREATE_LOCK = threading.Lock()


def load_or_create_push(backend: _SecretStore) -> HostPushKey:
    """Load ``host/push`` or create one atomically; fall back to ``keys/push.key``."""
    with _CREATE_LOCK:
        return _load_or_create_push_locked(backend)


def _load_or_create_push_locked(backend: _SecretStore) -> HostPushKey:
    try:
        stored = backend.get(_NAME)
    except SecretNotFound:
        stored = ""
    if stored:
        return _from_private_bytes(unb64u(stored))
    private = X25519PrivateKey.generate()
    encoded = b64u(
        private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
    )
    try:
        backend.set(_NAME, encoded)
    except SecretBackendReadOnly:
        existing = _read_local()
        if existing:
            return _from_private_bytes(existing)
        try:
            _write_local(encoded)
        except FileExistsError:
            existing = _read_local()
            if existing:
                return _from_private_bytes(existing)
            raise
        return _from_private(private)
    try:
        persisted = backend.get(_NAME)
    except SecretNotFound:
        persisted = ""
    if persisted:
        return _from_private_bytes(unb64u(persisted))
    return _from_private(private)


def _from_private(private: X25519PrivateKey) -> HostPushKey:
    return HostPushKey(
        public_key=private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ),
        _private=private,
    )


def _from_private_bytes(raw: bytes) -> HostPushKey:
    if len(raw) != 32:
        raise ValueError("host/push is not a 32-byte X25519 key")
    return _from_private(X25519PrivateKey.from_private_bytes(raw))


def _read_local() -> bytes:
    path = Paths.from_env().keys / _LOCAL_FILE
    if not path.is_file():
        return b""
    text = path.read_text(encoding="ascii").strip()
    if not text:
        return b""
    register(_NAME, text)
    return unb64u(text)


def _write_local(encoded: str) -> None:
    path = Paths.from_env().keys / _LOCAL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, (encoded + "\n").encode("ascii"))
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    register(_NAME, encoded)


def _b64u_decode(text: str) -> bytes:
    try:
        return unb64u(text)
    except ValueError as exc:
        raise EnvelopeError("bad envelope") from exc


_LOW_ORDER_PROBE = bytes([1]) * 32


def validate_public_key(raw: bytes) -> bytes:
    """Reject malformed and low-order X25519 public keys (all-zero shared secret)."""
    if len(raw) != 32:
        raise ValueError("X25519 public key must be 32 bytes")
    try:
        shared = crypto_scalarmult(_LOW_ORDER_PROBE, raw)
    except (CryptoError, RuntimeError) as exc:
        raise ValueError("low-order X25519 public key") from exc
    if len(shared) != 32 or not any(shared):
        raise ValueError("low-order X25519 public key")
    return raw


def _x25519_public(raw: bytes) -> bytes:
    return validate_public_key(raw)


def build_envelope(
    host_key: HostPushKey,
    device_pubkey_x25519: bytes,
    *,
    kid: str,
    plaintext: Mapping[str, object],
    ts: int | None = None,
    nonce: bytes | None = None,
    ttl: int = MAX_TTL_S,
) -> dict[str, object]:
    """Build a sealed envelope v1 for one device (D7)."""
    if not kid:
        raise ValueError("kid is required")
    if ttl <= 0 or ttl > MAX_TTL_S:
        raise ValueError(f"ttl must be between 1 and {MAX_TTL_S} seconds")
    if nonce is None:
        nonce = secrets.token_bytes(NONCE_BYTES)
    if len(nonce) != NONCE_BYTES:
        raise ValueError(f"nonce must be {NONCE_BYTES} bytes")
    now = int(time.time()) if ts is None else int(ts)
    device_pub = _x25519_public(device_pubkey_x25519)
    # The metadata is repeated inside the box so an untrusted relay cannot rewrite
    # ts/exp/kid/n and turn a replay into a "fresh" envelope.
    sealed = {
        "meta": {
            "v": ENVELOPE_VERSION,
            "kid": kid,
            "ts": now,
            "exp": now + ttl,
            "n": b64u(nonce),
        },
        "plaintext": dict(plaintext),
    }
    message = json.dumps(sealed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    ciphertext = crypto_box(message, nonce, device_pub, host_key.private_bytes())
    return {
        "v": ENVELOPE_VERSION,
        "kid": kid,
        "ts": now,
        "exp": now + ttl,
        "n": b64u(nonce),
        "ct": b64u(ciphertext),
    }


def open_envelope(
    device_private_x25519: bytes,
    envelope: Mapping[str, object],
    *,
    host_pubkey_x25519: bytes,
    kid: str,
    now: int,
    last_ts: int = 0,
    seen_nonces: set[bytes] | None = None,
) -> tuple[dict[str, Any], int]:
    """Reference decoder: open the box, then validate authenticated metadata.

    Outer metadata (v/kid/ts/exp/n) is compared with the copy sealed inside ``ct``.
    Expiry and replay checks use only the authenticated copy. Callers that persist
    replay state pass the same mutable ``seen_nonces`` set; distinct envelopes in the
    same second remain valid while an exact nonce replay is refused.
    """
    version = envelope.get("v")
    (outer_ts, outer_exp) = (envelope.get("ts"), envelope.get("exp"))
    nonce_text = envelope.get("n")
    ciphertext_text = envelope.get("ct")
    if (
        version != ENVELOPE_VERSION
        or envelope.get("kid") != kid
        or not isinstance(outer_ts, int)
        or isinstance(outer_ts, bool)
        or not isinstance(outer_exp, int)
        or isinstance(outer_exp, bool)
        or not isinstance(nonce_text, str)
        or not isinstance(ciphertext_text, str)
    ):
        raise EnvelopeError("bad envelope")
    nonce = _b64u_decode(nonce_text)
    if len(nonce) != NONCE_BYTES:
        raise EnvelopeError("bad envelope")
    ciphertext = _b64u_decode(ciphertext_text)
    if len(ciphertext) < 16:
        raise EnvelopeError("bad envelope")
    if len(device_private_x25519) != 32 or len(host_pubkey_x25519) != 32:
        raise EnvelopeError("bad envelope")
    try:
        plaintext = crypto_box_open(ciphertext, nonce, host_pubkey_x25519, device_private_x25519)
        decoded = json.loads(plaintext.decode("utf-8"))
    except (CryptoError, ValueError, UnicodeDecodeError):
        raise EnvelopeError("bad envelope") from None
    if not isinstance(decoded, dict):
        raise EnvelopeError("bad envelope")
    sealed = cast("dict[str, Any]", decoded)
    meta = sealed.get("meta")
    body = sealed.get("plaintext")
    if not isinstance(meta, dict) or not isinstance(body, dict):
        raise EnvelopeError("bad envelope")
    meta_obj = cast("dict[str, object]", meta)
    ts = meta_obj.get("ts")
    exp = meta_obj.get("exp")
    if (
        meta_obj.get("v") != ENVELOPE_VERSION
        or meta_obj.get("kid") != kid
        or meta_obj.get("kid") != envelope.get("kid")
        or meta_obj.get("ts") != outer_ts
        or meta_obj.get("exp") != outer_exp
        or meta_obj.get("n") != nonce_text
        or not isinstance(ts, int)
        or isinstance(ts, bool)
        or not isinstance(exp, int)
        or isinstance(exp, bool)
    ):
        raise EnvelopeError("bad envelope")
    if exp > ts + MAX_TTL_S or exp <= ts:
        raise EnvelopeError("bad envelope")
    if ts > now + _FUTURE_SKEW_S:
        raise EnvelopeError("bad envelope")
    if exp < now:
        raise EnvelopeError("expired envelope")
    if ts < last_ts:
        raise EnvelopeError("replayed envelope")
    if seen_nonces is not None:
        if nonce in seen_nonces:
            raise EnvelopeError("replayed envelope")
        seen_nonces.add(nonce)
    return cast("dict[str, Any]", body), ts
