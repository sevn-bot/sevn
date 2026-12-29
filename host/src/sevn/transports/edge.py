"""Edge runtime control handlers (plan 0080 D4): peer hello, webhooks and presence.

The edge is untrusted. Every relayed peer hello and presence query is verified against a
live paired device before it can open a peer or answer presence. Hook bodies arrive once
(base64 over the local link bridge), are verified through the existing signed-webhook path
and are never logged here.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections.abc import Mapping
from typing import cast

import httpx
from sqlalchemy.exc import SQLAlchemyError

from sevn.identity import devices, handshake
from sevn.identity.keys import HostIdentity
from sevn.log import logger
from sevn.protocol.hub import Hub
from sevn.routines.webhooks import MAX_BODY, WebhookError, accept, parse_headers
from sevn.secrets.errors import SecretsBackendError

EDGE_MAX_SKEW_S = 60
EDGE_NONCE_BYTES = 16
_HTTP_TIMEOUT_S = 10.0
_used_nonces: dict[tuple[str, str, str, str], float] = {}


def _checked_ts(ts: object, now: int | None = None) -> int | None:
    if isinstance(ts, bool) or not isinstance(ts, int):
        return None
    current = int(time.time()) if now is None else now
    return ts if abs(current - ts) <= EDGE_MAX_SKEW_S else None


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _edge_nonce(value: object) -> str | None:
    text = _as_text(value)
    if not text:
        return None
    try:
        raw = handshake.unb64u(text)
    except ValueError:
        return None
    if len(raw) != EDGE_NONCE_BYTES or handshake.b64u(raw) != text:
        return None
    return text


def _consume_nonce(kind: str, host_id: str, device_id: str, nonce: str) -> bool:
    now = time.monotonic()
    if len(_used_nonces) > 4096:
        cutoff = now
        for key, expires in list(_used_nonces.items()):
            if expires <= cutoff:
                del _used_nonces[key]
    key = (kind, host_id, device_id, nonce)
    expires = _used_nonces.get(key)
    if expires is not None and expires > now:
        return False
    _used_nonces[key] = now + EDGE_MAX_SKEW_S * 2
    return True


async def verify_peer_hello(
    host_id: str, hello: dict[str, object], *, now: int | None = None
) -> bool:
    """A relayed peer hello is valid only for a live paired device and a fresh signature."""
    device_id = _as_text(hello.get("device_id"))
    ts = _checked_ts(hello.get("ts"), now)
    nonce = _edge_nonce(hello.get("nonce"))
    sig = _as_text(hello.get("sig"))
    if not device_id or not sig or ts is None or nonce is None:
        return False
    try:
        device = await devices.live_device(device_id)
    except SQLAlchemyError:
        logger.error("edge peer device lookup failed")
        return False
    if device is None:
        return False
    try:
        handshake.verify_peer_hello(device.pubkey_ed25519, host_id, device_id, ts, nonce, sig)
    except handshake.BadSignature:
        return False
    return _consume_nonce("peer", host_id, device_id, nonce)


async def verify_presence(
    host_id: str,
    device_id: str,
    ts: object,
    nonce_value: object,
    sig: str,
    *,
    now: int | None = None,
) -> bool:
    """Verify a signed presence query against a live paired device."""
    checked = _checked_ts(ts, now)
    nonce = _edge_nonce(nonce_value)
    if not device_id or not sig or checked is None or nonce is None:
        return False
    try:
        device = await devices.live_device(device_id)
    except SQLAlchemyError:
        logger.error("edge presence device lookup failed")
        return False
    if device is None:
        return False
    try:
        handshake.verify_presence(device.pubkey_ed25519, host_id, device_id, checked, nonce, sig)
    except handshake.BadSignature:
        return False
    return _consume_nonce("presence", host_id, device_id, nonce)


def parse_turn_credentials(value: object) -> dict[str, object] | None:
    """Validate the edge `/v1/turn` response before handing it to sevn-link."""
    if not isinstance(value, dict):
        return None
    data = cast("dict[str, object]", value)
    raw_urls = data.get("urls")
    if not isinstance(raw_urls, list):
        return None
    items = cast("list[object]", raw_urls)
    urls = [item for item in items if isinstance(item, str) and item.strip()]
    if not urls or len(urls) != len(items):
        return None
    username = data.get("username")
    credential = data.get("credential")
    ttl = data.get("ttl", 3600)
    if (
        not isinstance(username, str)
        or not username
        or not isinstance(credential, str)
        or not credential
        or isinstance(ttl, bool)
        or not isinstance(ttl, int)
        or ttl <= 0
        or ttl > 3600
    ):
        return None
    return {"urls": urls, "username": username, "credential": credential, "ttl": ttl}


async def fetch_turn_credentials(
    identity: HostIdentity,
    edge_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, object] | None:
    """Fetch signed host TURN credentials for the host's relay allocation (D6)."""
    from sevn.api.push import sign_push_headers

    base = edge_url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return None
    body = b"{}"
    headers = {"content-type": "application/json", **sign_push_headers(identity, body)}
    url = f"{base}/v1/turn"

    async def post(caller: httpx.AsyncClient) -> httpx.Response:
        return await caller.post(url, headers=headers, content=body, timeout=_HTTP_TIMEOUT_S)

    try:
        if client is not None:
            response = await post(client)
        else:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as created:
                response = await post(created)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        parsed: object = response.json()
    except ValueError:
        return None
    return parse_turn_credentials(parsed)


def _hook_error(status: int, code: str) -> dict[str, object]:
    return {"status": status, "body": json.dumps({"error": code}, separators=(",", ":"))}


async def accept_edge_hook(
    hub: Hub, route_id: str, headers: Mapping[str, object], body: str
) -> dict[str, object]:
    """Run one edge-forwarded webhook through the existing signed local acceptance path."""
    if not route_id:
        return _hook_error(404, "not_found")
    try:
        raw = base64.b64decode(body.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error):
        return _hook_error(400, "invalid_params")
    if len(raw) > MAX_BODY:
        return _hook_error(413, "body_too_large")
    lowered = {
        str(name).lower(): value for name, value in headers.items() if isinstance(value, str)
    }
    try:
        digest, delivery = parse_headers(
            lowered.get("x-sevn-signature"), lowered.get("x-sevn-delivery")
        )
        job_id = await accept(hub, route_id, digest, delivery, raw)
    except WebhookError as exc:
        return _hook_error(exc.status, exc.code)
    except SecretsBackendError:
        return _hook_error(503, "secrets_unavailable")
    except SQLAlchemyError:
        logger.error("webhook persistence failed")
        return _hook_error(500, "webhook_persistence_failed")
    if job_id is None:
        return {"status": 200, "body": json.dumps({"duplicate": True}, separators=(",", ":"))}
    return {
        "status": 202,
        "body": json.dumps({"job_id": job_id}, separators=(",", ":")),
    }
