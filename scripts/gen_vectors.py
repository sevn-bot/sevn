"""Write contracts/vectors/handshake_ws.json from the D3 reference (plan 0055).

The seeds and nonces are fixed ASCII strings, so the output is deterministic.
They are test-only: never use these keys anywhere else.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sevn.identity import handshake, pair_edge
from sevn.identity.keys import fingerprint, host_id_for

_ROOT = Path(__file__).resolve().parents[1]
_OUT = _ROOT / "contracts" / "vectors" / "handshake_ws.json"
_DTLS_OUT = _ROOT / "contracts" / "vectors" / "handshake.json"
_PAIR_OUT = _ROOT / "contracts" / "vectors" / "pair_edge.json"

_HOST_SEED = b"sevn-test-vector-host-seed-00001"
_DEVICE_SEED = b"sevn-test-vector-device-seed-001"
_DTLS_HOST_CERT = b"sevn-test-vector-dtls-host-cert-0001"
_DTLS_DEVICE_CERT = b"sevn-test-vector-dtls-device-cert-01"
_DTLS_CASES: tuple[tuple[str, bytes], ...] = (
    ("edge_udp", b"sevn-test-vector-dtls-nonce-0001"),
    ("edge_turn_tls", b"sevn-test-vector-dtls-nonce-0002"),
    ("edge_lan_fallback", b"sevn-test-vector-dtls-nonce-0003"),
)
_CASES: tuple[tuple[str, bytes, str], ...] = (
    ("tailscale_serve_https", b"sevn-test-vector-nonce-000000001", "wss://mac.tailnet.ts.net"),
    ("overlay_ipv4_plain_ws", b"sevn-test-vector-nonce-000000002", "ws://100.101.102.103:8787"),
    ("overlay_ipv6_port", b"sevn-test-vector-nonce-000000003", "wss://[fd7a:115c:a1e0::1]:8443"),
)
_LAYOUT = {
    "auth_message": (
        "utf8('sevn-v1|auth|ws|') || nonce(32 raw bytes) || sha256(utf8(origin))"
        " || utf8(host_pubkey_fp)"
    ),
    "challenge_message": "utf8('sevn-v1|chal|ws|') || nonce(32 raw bytes) || sha256(utf8(origin))",
    "encoding": (
        "nonce, public keys and signatures are base64url without padding;"
        " seeds and messages are lowercase hex"
    ),
    "host_id": "'host_' + lowercase(base32-nopad(sha256(host_pubkey)))[:26]",
    "host_pubkey_fp": "base64url-nopad(sha256(host_pubkey)[:16])",
    "signature": "Ed25519 (RFC 8032), 64 bytes",
}
_DESCRIPTION = (
    "D3 direct-transport handshake vectors (plan 0055)."
    " Test-only keys: never use these seeds anywhere else."
)


def _raw_public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def build_vectors() -> dict[str, object]:
    host = Ed25519PrivateKey.from_private_bytes(_HOST_SEED)
    device = Ed25519PrivateKey.from_private_bytes(_DEVICE_SEED)
    host_pub = _raw_public(host)
    host_fp = handshake.fingerprint(host_pub)
    cases: list[dict[str, str]] = []
    for name, nonce, origin in _CASES:
        cases.append(
            {
                "auth_message_hex": handshake.auth_message(nonce, origin, host_fp).hex(),
                "challenge_message_hex": handshake.challenge_message(nonce, origin).hex(),
                "device_sig": handshake.sign_auth(device, nonce, origin, host_fp),
                "host_sig": handshake.sign_challenge(host, nonce, origin),
                "name": name,
                "nonce": handshake.b64u(nonce),
                "origin": origin,
                "origin_sha256_hex": hashlib.sha256(origin.encode("utf-8")).hexdigest(),
            }
        )
    return {
        "cases": cases,
        "description": _DESCRIPTION,
        "device": {
            "pubkey": handshake.b64u(_raw_public(device)),
            "seed_hex": _DEVICE_SEED.hex(),
        },
        "host": {
            "host_id": host_id_for(host_pub),
            "pubkey": handshake.b64u(host_pub),
            "pubkey_fp": host_fp,
            "seed_hex": _HOST_SEED.hex(),
        },
        "layout": _LAYOUT,
        "version": 1,
    }


def render_vectors() -> str:
    """Canonical ``handshake_ws.json`` body, including the trailing newline."""
    return json.dumps(build_vectors(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def build_dtls_vectors() -> dict[str, object]:
    """The DTLS-bound D3 vectors (plan 0080): fingerprints bind both DTLS stacks."""
    host = Ed25519PrivateKey.from_private_bytes(_HOST_SEED)
    device = Ed25519PrivateKey.from_private_bytes(_DEVICE_SEED)
    host_pub = _raw_public(host)
    device_pub = _raw_public(device)
    host_dtls_fp = handshake.dtls_fingerprint(_DTLS_HOST_CERT)
    client_dtls_fp = handshake.dtls_fingerprint(_DTLS_DEVICE_CERT)
    cases: list[dict[str, str]] = []
    for name, nonce in _DTLS_CASES:
        if len(nonce) != 32:
            raise ValueError(f"dtls vector nonce for {name} must be 32 bytes")
        cases.append(
            {
                "auth_message_hex": handshake.dtls_auth_message(
                    nonce, host_dtls_fp, client_dtls_fp
                ).hex(),
                "challenge_message_hex": handshake.dtls_challenge_message(
                    nonce, client_dtls_fp, host_dtls_fp
                ).hex(),
                "client_fp": client_dtls_fp,
                "device_sig": handshake.sign_dtls_auth(device, nonce, host_dtls_fp, client_dtls_fp),
                "host_fp": host_dtls_fp,
                "host_sig": handshake.sign_dtls_challenge(
                    host, nonce, client_dtls_fp, host_dtls_fp
                ),
                "name": name,
                "nonce": handshake.b64u(nonce),
            }
        )
    return {
        "cases": cases,
        "description": (
            "D3 DTLS-bound handshake vectors (plan 0080). Test-only keys and certificates:"
            " never use these seeds, certs or keys anywhere else."
        ),
        "device": {
            "cert_hex": _DTLS_DEVICE_CERT.hex(),
            "dtls_fp": client_dtls_fp,
            "pubkey": handshake.b64u(device_pub),
            "seed_hex": _DEVICE_SEED.hex(),
        },
        "host": {
            "cert_hex": _DTLS_HOST_CERT.hex(),
            "dtls_fp": host_dtls_fp,
            "host_id": host_id_for(host_pub),
            "pubkey": handshake.b64u(host_pub),
            "pubkey_fp": handshake.fingerprint(host_pub),
            "seed_hex": _HOST_SEED.hex(),
        },
        "layout": {
            "auth_message": (
                "utf8('sevn-v1|auth|') || nonce(32 raw bytes) || utf8(host_fp) || utf8(client_fp)"
            ),
            "challenge_message": (
                "utf8('sevn-v1|chal|') || nonce(32 raw bytes) || utf8(client_fp) || utf8(host_fp)"
            ),
            "encoding": (
                "nonce and signatures are base64url without padding; fingerprints are"
                " lowercase hex; messages and certificates are lowercase hex"
            ),
            "fingerprint": (
                "lowercase hex SHA-256 of the DER DTLS certificate (64 chars, no colons)"
            ),
            "signature": "Ed25519 (RFC 8032), 64 bytes",
        },
        "version": 1,
    }


def render_dtls_vectors() -> str:
    """Canonical ``handshake.json`` body, including the trailing newline."""
    return json.dumps(build_dtls_vectors(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _pair_b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _pair_canon(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def build_pair_vectors() -> dict[str, object]:
    """Edge pairing derivation and sealed frames (plan 0080 follow-up)."""
    ticket_bytes = b"sevn-test-vector-pair-ticket-001"
    ticket = _pair_b64u(ticket_bytes)
    host_seed = b"sevn-test-vector-pair-host-seed1"
    device_seed = b"sevn-test-vector-pair-device-sd1"
    x_seed = b"sevn-test-vector-pair-x25519-sd1"
    push_seed = b"sevn-test-vector-pair-push-sd001"
    nonce_raw = b"sevn-test-vector-pair-nonce-0001"
    reply_nonce_raw = b"sevn-vec-iv1"
    if len(reply_nonce_raw) != 12:
        raise ValueError("pair vector reply nonce must be 12 bytes")
    host = Ed25519PrivateKey.from_private_bytes(host_seed)
    device = Ed25519PrivateKey.from_private_bytes(device_seed)
    x25519 = X25519PrivateKey.from_private_bytes(x_seed)
    push = X25519PrivateKey.from_private_bytes(push_seed)

    def raw(key: Any) -> bytes:
        return key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )

    host_pub = raw(host)
    device_pub = raw(device)
    host_id = host_id_for(host_pub)
    digest = hashlib.sha256(ticket.encode()).digest()
    labels = (
        pair_edge.LOOKUP_LABEL,
        pair_edge.DEVICE_TO_HOST_LABEL,
        pair_edge.HOST_TO_DEVICE_LABEL,
    )

    def derive(label: str, length: int) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=length,
            salt=None,
            info=(label + host_id).encode(),
        ).derive(digest)

    pair_id = _pair_b64u(derive(labels[0], 16))
    d2h_key = derive(labels[1], 32)
    h2d_key = derive(labels[2], 32)
    nonce = _pair_b64u(nonce_raw)
    aad_request = f"{labels[1]}{host_id}|{pair_id}".encode()
    aad_response = f"{labels[2]}{host_id}|{pair_id}".encode()
    request_fields = {
        "device_name": "Kitchen phone",
        "device_pubkey_ed25519": _pair_b64u(device_pub),
        "device_pubkey_x25519": _pair_b64u(raw(x25519)),
        "platform": "web",
    }
    request_plain = _pair_canon(request_fields)
    request_ct = AESGCM(d2h_key).encrypt(nonce_raw[:12], request_plain, aad_request)
    hello = {
        "t": "pair.hello",
        "pair_id": pair_id,
        "nonce": nonce,
        "ct": _pair_b64u(request_ct),
    }
    paired = {
        "t": "paired",
        "device_id": "dev_vector_phone",
        "host_id": host_id,
        "host_pubkey": _pair_b64u(host_pub),
        "scope": "member",
        "host_push_pubkey": _pair_b64u(raw(push)),
    }
    response_plain = _pair_canon(paired)
    response_ct = reply_nonce_raw + AESGCM(h2d_key).encrypt(
        reply_nonce_raw, response_plain, aad_response
    )
    sig_message = (
        pair_edge.RESPONSE_SIG_PREFIX
        + host_id.encode()
        + b"|"
        + nonce_raw
        + b"|"
        + hashlib.sha256(response_ct).digest()
    )
    return {
        "version": 1,
        "description": (
            "Edge pairing vectors (sevn-v1|pair). Test-only ticket, keys and nonce:"
            " never use them anywhere else."
        ),
        "layout": {
            "digest": "sha256(utf8(ticket)) raw 32 bytes; the host stores only its lowercase hex",
            "hkdf": "HKDF-SHA256(salt empty, ikm=digest, info=utf8(label || host_id))",
            "lookup_label": labels[0],
            "device_to_host_label": labels[1],
            "host_to_device_label": labels[2],
            "pair_id": "base64url-nopad(HKDF-SHA256(digest, lookup_label||host_id, 16))",
            "keys": (
                "32-byte HKDF-SHA256 outputs with device_to_host_label/host_to_device_label"
                " concatenated with host_id"
            ),
            "aad": "utf8(label || host_id || '|' || pair_id)",
            "plaintext": (
                "canonical JSON: sorted keys, compact separators, UTF-8,"
                " omit absent optional fields"
            ),
            "nonce": (
                "32 random bytes base64url-nopad for each request; request AES-GCM"
                " IV=nonce[0:12]; each response draws a fresh 12-byte reply nonce"
            ),
            "aead": (
                "AES-256-GCM; request ct is base64url-nopad(ciphertext || 16-byte tag);"
                " response ct is base64url-nopad(reply_nonce(12) || ciphertext || 16-byte tag)"
                " and the response IV is reply_nonce"
            ),
            "response_signature": (
                "Ed25519 by host key over utf8('sevn-v1|pair|paired|') || host_id || '|' ||"
                " request nonce(32 raw) || '|' || sha256(whole response ct field raw 32)"
            ),
        },
        "ticket": ticket,
        "ticket_hash_hex": digest.hex(),
        "host_id": host_id,
        "pair_id": pair_id,
        "device_to_host_key_hex": d2h_key.hex(),
        "host_to_device_key_hex": h2d_key.hex(),
        "host": {
            "seed_hex": host_seed.hex(),
            "pubkey": _pair_b64u(host_pub),
            "pubkey_fp": fingerprint(host_pub),
        },
        "device": {
            "seed_hex": device_seed.hex(),
            "pubkey": _pair_b64u(device_pub),
            "x25519_seed_hex": x_seed.hex(),
            "pubkey_x25519": _pair_b64u(raw(x25519)),
        },
        "host_push_pubkey": _pair_b64u(raw(push)),
        "nonce": nonce,
        "request": {
            "fields": request_fields,
            "plaintext": request_plain.decode("utf-8"),
            "plaintext_hex": request_plain.hex(),
            "aad": aad_request.decode("utf-8"),
            "iv_hex": nonce_raw[:12].hex(),
            "ct": _pair_b64u(request_ct),
            "hello": hello,
        },
        "response": {
            "paired": paired,
            "plaintext": response_plain.decode("utf-8"),
            "plaintext_hex": response_plain.hex(),
            "aad": aad_response.decode("utf-8"),
            "reply_nonce_hex": reply_nonce_raw.hex(),
            "iv_hex": reply_nonce_raw.hex(),
            "ct": _pair_b64u(response_ct),
            "message_hex": sig_message.hex(),
            "sig": _pair_b64u(host.sign(sig_message)),
        },
    }


def render_pair_vectors() -> str:
    """Canonical ``pair_edge.json`` body, including the trailing newline."""
    return json.dumps(build_pair_vectors(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the handshake test vectors")
    parser.add_argument("--out", type=Path, default=_OUT)
    parser.add_argument("--dtls-out", type=Path, default=_DTLS_OUT)
    parser.add_argument("--pair-out", type=Path, default=_PAIR_OUT)
    args = parser.parse_args()
    out = args.out if isinstance(args.out, Path) else Path(str(args.out))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_vectors(), encoding="utf-8")
    dtls_out = args.dtls_out if isinstance(args.dtls_out, Path) else Path(str(args.dtls_out))
    dtls_out.parent.mkdir(parents=True, exist_ok=True)
    dtls_out.write_text(render_dtls_vectors(), encoding="utf-8")
    pair_out = args.pair_out if isinstance(args.pair_out, Path) else Path(str(args.pair_out))
    pair_out.parent.mkdir(parents=True, exist_ok=True)
    pair_out.write_text(render_pair_vectors(), encoding="utf-8")


if __name__ == "__main__":
    main()
