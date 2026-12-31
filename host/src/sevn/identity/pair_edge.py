"""Edge pairing crypto (plan 0080 follow-up D2).

The edge is untrusted: both sides derive keys from ``SHA-256(ticket)`` with HKDF-SHA256 and
separate labels, bind the protocol/direction/host/pair id in AES-256-GCM associated data, and
the host signs the encrypted response plus the device's nonce.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from sevn.identity.keys import HostIdentity

LOOKUP_LABEL = "sevn-v1|pair|lookup|"
DEVICE_TO_HOST_LABEL = "sevn-v1|pair|device-to-host|"
HOST_TO_DEVICE_LABEL = "sevn-v1|pair|host-to-device|"
RESPONSE_SIG_PREFIX = b"sevn-v1|pair|paired|"
NONCE_BYTES = 32
REQUEST_GCM_NONCE_BYTES = 12
REPLY_NONCE_BYTES = 12
MIN_RESPONSE_CT_BYTES = REPLY_NONCE_BYTES + 16
PAIR_ID_BYTES = 16
KEY_BYTES = 32
_REQUEST_KEYS = frozenset(
    {"device_pubkey_ed25519", "device_pubkey_x25519", "device_name", "platform"}
)
_REQUIRED_REQUEST_KEYS = frozenset({"device_pubkey_ed25519", "device_name", "platform"})


@dataclass(frozen=True, slots=True)
class PairKeys:
    pair_id: str
    device_to_host: bytes
    host_to_device: bytes


@dataclass(frozen=True, slots=True)
class OpenedRequest:
    fields: dict[str, str]
    nonce_b64: str
    nonce_bytes: bytes
    ct_bytes: bytes
    pair_id: str


@dataclass(frozen=True, slots=True)
class SealedResponse:
    ct: str
    sig: str


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64u(text: object) -> bytes:
    if not isinstance(text, str) or not text or any(ch not in _B64URL for ch in text):
        raise ValueError("invalid base64url")
    if len(text) % 4 == 1:
        raise ValueError("invalid base64url")
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except binascii.Error as exc:
        raise ValueError("invalid base64url") from exc
    if b64u(raw) != text:
        raise ValueError("invalid base64url")
    return raw


_B64URL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def ticket_digest(ticket: str) -> bytes:
    return hashlib.sha256(ticket.encode()).digest()


def _derive(digest: bytes, label: str, host_id: str, length: int) -> bytes:
    if len(digest) != 32:
        raise ValueError("ticket digest must be 32 bytes")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=None,
        info=(label + host_id).encode(),
    ).derive(digest)


def derive_keys(ticket_hash: bytes, host_id: str) -> PairKeys:
    return PairKeys(
        pair_id=b64u(_derive(ticket_hash, LOOKUP_LABEL, host_id, PAIR_ID_BYTES)),
        device_to_host=_derive(ticket_hash, DEVICE_TO_HOST_LABEL, host_id, KEY_BYTES),
        host_to_device=_derive(ticket_hash, HOST_TO_DEVICE_LABEL, host_id, KEY_BYTES),
    )


def _aad(label: str, host_id: str, pair_id: str) -> bytes:
    return f"{label}{host_id}|{pair_id}".encode()


def _canonical(value: Mapping[str, object]) -> bytes:
    cleaned = {key: item for key, item in value.items() if item is not None}
    return json.dumps(
        cleaned,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


def normalize_request_fields(fields: object) -> dict[str, str]:
    if not isinstance(fields, Mapping):
        raise ValueError("pairing fields must be an object")
    mapping = cast("Mapping[str, object]", fields)
    keys = set(mapping.keys())
    if not _REQUIRED_REQUEST_KEYS <= keys or not keys <= _REQUEST_KEYS:
        raise ValueError("invalid pairing fields")
    out: dict[str, str] = {}
    for key, value in mapping.items():
        if not isinstance(value, str) or value == "":
            raise ValueError("invalid pairing field")
        out[key] = value
    return out


def seal_request_with_digest(
    ticket_hash: bytes,
    host_id: str,
    fields: Mapping[str, object],
    nonce: object,
) -> dict[str, str]:
    normalized = normalize_request_fields(fields)
    if not isinstance(nonce, bytes) or len(nonce) != NONCE_BYTES:
        raise ValueError("pairing nonce must be 32 bytes")
    keys = derive_keys(ticket_hash, host_id)
    ct = AESGCM(keys.device_to_host).encrypt(
        nonce[:REQUEST_GCM_NONCE_BYTES],
        _canonical(normalized),
        _aad(DEVICE_TO_HOST_LABEL, host_id, keys.pair_id),
    )
    return {
        "t": "pair.hello",
        "pair_id": keys.pair_id,
        "nonce": b64u(nonce),
        "ct": b64u(ct),
    }


def seal_request(
    ticket: str,
    host_id: str,
    fields: Mapping[str, object],
    *,
    nonce: bytes | None = None,
) -> dict[str, str]:
    return seal_request_with_digest(
        ticket_digest(ticket),
        host_id,
        fields,
        secrets.token_bytes(NONCE_BYTES) if nonce is None else nonce,
    )


def open_request(hello: object, ticket_hash: bytes, host_id: str) -> OpenedRequest | None:
    if not isinstance(hello, Mapping):
        return None
    frame = cast("Mapping[str, object]", hello)
    pair_id = frame.get("pair_id")
    nonce_b64 = frame.get("nonce")
    ct_b64 = frame.get("ct")
    if not all(isinstance(item, str) and item for item in (pair_id, nonce_b64, ct_b64)):
        return None
    pair_text = cast("str", pair_id)
    if not pair_text.isascii():
        return None
    try:
        keys = derive_keys(ticket_hash, host_id)
        nonce_text = cast("str", nonce_b64)
        ct_text = cast("str", ct_b64)
        if not secrets.compare_digest(pair_text, keys.pair_id):
            return None
        nonce = unb64u(nonce_text)
        if len(nonce) != NONCE_BYTES:
            return None
        ct = unb64u(ct_text)
        plain = AESGCM(keys.device_to_host).decrypt(
            nonce[:REQUEST_GCM_NONCE_BYTES],
            ct,
            _aad(DEVICE_TO_HOST_LABEL, host_id, keys.pair_id),
        )
        parsed: object = json.loads(plain.decode("utf-8"))
        fields = normalize_request_fields(parsed)
    except (ValueError, UnicodeDecodeError, InvalidTag):
        return None
    return OpenedRequest(
        fields=fields,
        nonce_b64=nonce_text,
        nonce_bytes=nonce,
        ct_bytes=ct,
        pair_id=keys.pair_id,
    )


def response_signature_message(host_id: str, nonce: bytes, ct: bytes) -> bytes:
    return (
        RESPONSE_SIG_PREFIX + host_id.encode() + b"|" + nonce + b"|" + hashlib.sha256(ct).digest()
    )


def seal_response(
    ticket_hash: bytes,
    identity: HostIdentity,
    nonce_b64: str,
    paired: Mapping[str, object],
) -> SealedResponse:
    nonce = unb64u(nonce_b64)
    if len(nonce) != NONCE_BYTES:
        raise ValueError("pairing nonce must be 32 bytes")
    keys = derive_keys(ticket_hash, identity.host_id)
    # A fresh reply nonce per response prevents GCM nonce reuse when an untrusted edge
    # replays the same request or a ticket is parsed again after rollback.
    reply_nonce = secrets.token_bytes(REPLY_NONCE_BYTES)
    body = AESGCM(keys.host_to_device).encrypt(
        reply_nonce,
        _canonical(dict(paired)),
        _aad(HOST_TO_DEVICE_LABEL, identity.host_id, keys.pair_id),
    )
    ct = reply_nonce + body
    sig = identity.sign(response_signature_message(identity.host_id, nonce, ct))
    return SealedResponse(ct=b64u(ct), sig=b64u(sig))


def open_response(
    response: object,
    ticket_hash: bytes,
    host_id: str,
    nonce: bytes,
    host_pubkey: bytes,
) -> dict[str, object]:
    if not isinstance(response, Mapping):
        raise ValueError("invalid paired response")
    mapping = cast("Mapping[str, object]", response)
    ct_b64 = mapping.get("ct")
    sig_b64 = mapping.get("sig")
    if not isinstance(ct_b64, str) or not isinstance(sig_b64, str):
        raise ValueError("invalid paired response")
    ct = unb64u(ct_b64)
    sig = unb64u(sig_b64)
    if (
        len(nonce) != NONCE_BYTES
        or len(sig) != 64
        or len(host_pubkey) != 32
        or len(ct) < MIN_RESPONSE_CT_BYTES
    ):
        raise ValueError("invalid paired response")
    keys = derive_keys(ticket_hash, host_id)
    plain = AESGCM(keys.host_to_device).decrypt(
        ct[:REPLY_NONCE_BYTES],
        ct[REPLY_NONCE_BYTES:],
        _aad(HOST_TO_DEVICE_LABEL, host_id, keys.pair_id),
    )
    Ed25519PublicKey.from_public_bytes(host_pubkey).verify(
        sig, response_signature_message(host_id, nonce, ct)
    )
    parsed: Any = json.loads(plain.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("invalid paired response")
    return cast("dict[str, object]", parsed)
