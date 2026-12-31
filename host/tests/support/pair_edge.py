"""Independent reference for the edge pairing crypto vectors (plan 0080 follow-up)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

LOOKUP_LABEL = "sevn-v1|pair|lookup|"
D2H_LABEL = "sevn-v1|pair|device-to-host|"
H2D_LABEL = "sevn-v1|pair|host-to-device|"
SIG_PREFIX = b"sevn-v1|pair|paired|"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64u(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def raw_pub(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(pub: bytes) -> str:
    return b64u(hashlib.sha256(pub).digest()[:16])


def hkdf(digest: bytes, label: str, host_id: str, length: int = 32) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=None,
        info=(label + host_id).encode("utf-8"),
    ).derive(digest)


def derive(ticket: str, host_id: str) -> dict[str, Any]:
    digest = hashlib.sha256(ticket.encode("utf-8")).digest()
    return {
        "digest": digest,
        "pair_id": b64u(hkdf(digest, LOOKUP_LABEL, host_id, 16)),
        "d2h": hkdf(digest, D2H_LABEL, host_id, 32),
        "h2d": hkdf(digest, H2D_LABEL, host_id, 32),
    }


def canonical(value: dict[str, Any]) -> bytes:
    cleaned = {key: item for key, item in value.items() if item is not None}
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def aad(label: str, host_id: str, pair_id: str) -> bytes:
    return f"{label}{host_id}|{pair_id}".encode()


def build_hello(
    ticket: str,
    host_id: str,
    fields: dict[str, Any],
    *,
    nonce: bytes | None = None,
    d2h: bytes | None = None,
    pair_id: str | None = None,
    direction: str = "request",
) -> dict[str, Any]:
    import secrets

    derived = derive(ticket, host_id)
    nonce = secrets.token_bytes(32) if nonce is None else nonce
    pair_id = derived["pair_id"] if pair_id is None else pair_id
    key = derived["d2h"] if d2h is None else d2h
    label = D2H_LABEL if direction == "request" else H2D_LABEL
    iv = nonce[:12] if direction == "request" else nonce[12:24]
    ct = AESGCM(key).encrypt(iv, canonical(fields), aad(label, host_id, pair_id))
    return {
        "t": "pair.hello",
        "pair_id": pair_id,
        "nonce": b64u(nonce),
        "ct": b64u(ct),
    }


def open_hello(hello: dict[str, Any], ticket: str, host_id: str) -> dict[str, Any] | None:
    try:
        derived = derive(ticket, host_id)
        if hello.get("pair_id") != derived["pair_id"]:
            return None
        nonce = unb64u(str(hello["nonce"]))
        if len(nonce) != 32:
            return None
        ct = unb64u(str(hello["ct"]))
        plain = AESGCM(derived["d2h"]).decrypt(
            nonce[:12], ct, aad(D2H_LABEL, host_id, derived["pair_id"])
        )
        parsed = json.loads(plain.decode("utf-8"))
        if not isinstance(parsed, dict):
            return None
        return {"fields": parsed, "nonce": nonce}
    except (KeyError, ValueError, TypeError):
        return None


def sign_message(host_id: str, nonce: bytes, ct: bytes) -> bytes:
    return SIG_PREFIX + host_id.encode("utf-8") + b"|" + nonce + b"|" + hashlib.sha256(ct).digest()


def seal_response(
    ticket: str,
    host_id: str,
    nonce: bytes,
    paired: dict[str, Any],
    host_key: Ed25519PrivateKey,
    *,
    reply_nonce: bytes | None = None,
) -> tuple[str, str]:
    import secrets

    derived = derive(ticket, host_id)
    reply = secrets.token_bytes(12) if reply_nonce is None else reply_nonce
    if len(reply) != 12:
        raise ValueError("reply nonce must be 12 bytes")
    body = AESGCM(derived["h2d"]).encrypt(
        reply, canonical(paired), aad(H2D_LABEL, host_id, derived["pair_id"])
    )
    ct = reply + body
    sig = host_key.sign(sign_message(host_id, nonce, ct))
    return b64u(ct), b64u(sig)


def open_response(
    response: dict[str, Any],
    ticket: str,
    host_id: str,
    nonce: bytes,
    host_pubkey: bytes,
) -> dict[str, Any]:
    derived = derive(ticket, host_id)
    ct = unb64u(str(response["ct"]))
    if len(ct) < 12 + 16:
        raise ValueError("response ciphertext is too short")
    plain = AESGCM(derived["h2d"]).decrypt(
        ct[:12], ct[12:], aad(H2D_LABEL, host_id, derived["pair_id"])
    )
    Ed25519PublicKey.from_public_bytes(host_pubkey).verify(
        unb64u(str(response["sig"])), sign_message(host_id, nonce, ct)
    )
    parsed = json.loads(plain.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("response plaintext is not an object")
    return parsed


def load_vectors() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[3]
    return json.loads((root / "contracts" / "vectors" / "pair_edge.json").read_text("utf-8"))
