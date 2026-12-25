"""Device push registration, envelope v1 delivery and Live Activity payloads (plan 0080 D7).

``push.register`` stores the device's X25519 push key and APNs token on the host. The
host builds a sealed envelope (never plaintext) and POSTs it to the configured edge with
an Ed25519-signed request; the edge holds the APNs key and sends the envelope. Nothing
here logs a token, plaintext body or envelope ciphertext.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
from nacl.exceptions import CryptoError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import PushRegisterParams, PushRegisterResult
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.identity import push_keys
from sevn.identity.devices import PLATFORM_LIMIT, clean_name
from sevn.identity.handshake import b64u, unb64u
from sevn.identity.keys import HostIdentity
from sevn.identity.push_keys import HostPushKey
from sevn.log import logger
from sevn.paths import Paths
from sevn.protocol.hub import Hub
from sevn.protocol.registry import Ctx, method
from sevn.secrets.backends import open_backend
from sevn.secrets.errors import SecretsBackendError
from sevn.store.db import utcnow
from sevn.store.models import Device, PushRegistration

__all__ = [
    "PushDelivery",
    "PushError",
    "build_delivery",
    "dispatch_notifications",
    "live_activity_payload",
    "push_signing_message",
    "register",
    "send_delivery",
    "sign_push_headers",
]

_HTTP_TIMEOUT_S = 10.0
_ALLOWED_LIVE_FIELDS = ("running_count", "bot_name", "status")


class PushError(ProtocolError):
    """A refused push registration or delivery."""

    def __init__(self, code: Any, message: str) -> None:
        super().__init__(code, message)


@dataclass(frozen=True, slots=True)
class PushDelivery:
    """One signed request to the edge push relay. No plaintext is kept."""

    url: str
    headers: dict[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    envelope: dict[str, object] = field(default_factory=dict[str, object])


def push_signing_message(host_id: str, ts: int, body: bytes) -> bytes:
    """``"sevn-v1|push|" || host_id || ts || sha256_hex(body)`` (matches the edge)."""
    return (
        b"sevn-v1|push|"
        + host_id.encode("ascii")
        + str(ts).encode("ascii")
        + hashlib.sha256(body).hexdigest().encode("ascii")
    )


def sign_push_headers(
    identity: HostIdentity, body: bytes, *, ts: int | None = None
) -> dict[str, str]:
    """The host-auth headers for ``/v1/push`` (and the same helper signs ``/v1/turn``)."""
    moment = int(time.time()) if ts is None else int(ts)
    signature = identity.sign(push_signing_message(identity.host_id, moment, body))
    return {
        "X-Sevn-Host": identity.host_id,
        "X-Sevn-Ts": str(moment),
        "X-Sevn-Sig": b64u(signature),
    }


def _x25519_public(encoded: str) -> bytes:
    try:
        raw = unb64u(encoded)
        return push_keys.validate_public_key(raw)
    except ValueError as exc:
        raise PushError("invalid_params", "invalid x25519 key") from exc


async def register(
    device_id: str,
    *,
    pubkey_x25519: str | None = None,
    token: str | None = None,
    platform: str = "web",
) -> PushRegistration:
    """Store/update this device's push registration. Never logs the token."""
    normalized = b64u(_x25519_public(pubkey_x25519)) if pubkey_x25519 is not None else None
    cleaned_token = token.strip()[:512] if token is not None and token.strip() else None
    cleaned_platform = clean_name(platform, limit=PLATFORM_LIMIT) or "web"
    now = utcnow()
    async with open_session() as session:
        device = await session.get(Device, device_id)
        if device is None or device.revoked_at is not None:
            raise PushError("not_found", f"device not found: {device_id}")
        if normalized is not None:
            device.pubkey_x25519 = normalized
        row = await session.scalar(
            select(PushRegistration).where(PushRegistration.device_id == device_id)
        )
        if row is None:
            row = PushRegistration(
                id=new_id("push_"),
                device_id=device_id,
                pubkey_x25519=normalized or device.pubkey_x25519,
                token=cleaned_token,
                platform=cleaned_platform,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            if normalized is not None:
                row.pubkey_x25519 = normalized
            if cleaned_token is not None:
                row.token = cleaned_token
            row.platform = cleaned_platform
            row.updated_at = now
        await session.commit()
        return row


@method(
    "push.register",
    params=PushRegisterParams,
    result=PushRegisterResult,
    mutating=True,
)
async def push_register(ctx: Ctx, params: PushRegisterParams) -> PushRegisterResult:
    device_id = ctx.device_id
    if device_id is None or device_id == "":
        raise PushError("invalid_params", "push registration requires a paired device")
    await register(
        device_id,
        pubkey_x25519=params.pubkey_x25519,
        token=params.token,
        platform=params.platform,
    )
    return PushRegisterResult(device_id=device_id, registered=True)


def build_delivery(
    *,
    identity: HostIdentity,
    host_key: HostPushKey,
    edge_url: str,
    device_id: str,
    device_pubkey_x25519: str,
    apns_token: str | None,
    plaintext: Mapping[str, object],
    now: int | None = None,
) -> PushDelivery:
    """Seal one envelope and build the signed edge request body (no plaintext on wire)."""
    base = edge_url.strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        raise ValueError("edge_url must be an http:// or https:// URL")
    raw_pub = _x25519_public(device_pubkey_x25519)
    ts = int(time.time()) if now is None else int(now)
    envelope = push_keys.build_envelope(
        host_key,
        raw_pub,
        kid=device_id,
        plaintext=plaintext,
        ts=ts,
    )
    payload: dict[str, object] = {
        "device_id": device_id,
        "token": apns_token,
        "envelope": envelope,
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", **sign_push_headers(identity, body, ts=ts)}
    return PushDelivery(url=f"{base}/v1/push", headers=headers, body=body, envelope=envelope)


async def send_delivery(delivery: PushDelivery, *, client: httpx.AsyncClient | None = None) -> int:
    """POST the signed ciphertext request to the edge. Returns the HTTP status."""
    if client is not None:
        response = await client.post(
            delivery.url,
            headers=delivery.headers,
            content=delivery.body,
            timeout=_HTTP_TIMEOUT_S,
        )
        return response.status_code
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as created:
        response = await created.post(delivery.url, headers=delivery.headers, content=delivery.body)
        return response.status_code


async def dispatch_notifications(
    hub: Hub,
    *,
    bot_id: str,
    agent_id: str,
    title: str,
    body: str,
    seq: int,
    client: httpx.AsyncClient | None = None,
) -> int:
    """Push one finished notification to every live registered device (D7).

    The notification event itself carries only redacted text; each delivery seals its own
    envelope and POSTs it through the configured edge. Failures are logged by type/status only
    and never keep the notification path from completing.
    """
    edge_url = Settings.load().edge.url
    if edge_url is None:
        return 0
    try:
        async with open_session() as session:
            rows = list(
                await session.scalars(
                    select(PushRegistration)
                    .join(Device, Device.id == PushRegistration.device_id)
                    .where(Device.revoked_at.is_(None))
                    .where(PushRegistration.pubkey_x25519.is_not(None))
                )
            )
    except SQLAlchemyError:
        logger.warning("push recipients lookup failed")
        return 0
    # Web/Linux clients have no APNs token; only token-capable clients (iOS, plan 0090)
    # register one through push.register. Never send a token-less registration to the edge.
    recipients = [
        (row.device_id, row.pubkey_x25519, row.token)
        for row in rows
        if isinstance(row.pubkey_x25519, str)
        and row.pubkey_x25519
        and isinstance(row.token, str)
        and row.token != ""
    ]
    if not recipients:
        return 0
    try:
        host_key = await asyncio.to_thread(push_key_from_settings)
    except (OSError, ValueError, SecretsBackendError):
        logger.warning("push key unavailable; notification not pushed")
        return 0
    plaintext: dict[str, object] = {
        "bot_id": bot_id,
        "agent_id": agent_id,
        "title": title,
        "body": body,
        "seq": seq,
    }
    deliveries: list[PushDelivery] = []
    for device_id, pubkey_x25519, token in recipients:
        try:
            deliveries.append(
                build_delivery(
                    identity=hub.identity,
                    host_key=host_key,
                    edge_url=edge_url,
                    device_id=device_id,
                    device_pubkey_x25519=pubkey_x25519,
                    apns_token=token,
                    plaintext=plaintext,
                )
            )
        except (PushError, ValueError, CryptoError):
            continue
    if not deliveries:
        return 0
    own_client = client is None
    caller = client if client is not None else httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S)
    try:
        results: list[int | BaseException] = await asyncio.gather(
            *(send_delivery(delivery, client=caller) for delivery in deliveries),
            return_exceptions=True,
        )
    finally:
        if own_client:
            await caller.aclose()
    delivered = 0
    for result in results:
        if isinstance(result, BaseException):
            logger.warning("push delivery failed: {error}", error=type(result).__name__)
        elif 200 <= result < 300:
            delivered += 1
        else:
            logger.warning("push delivery failed: {error}", error=result)
    return delivered


def live_activity_payload(
    envelope: Mapping[str, object], state: Mapping[str, object]
) -> dict[str, object]:
    """An APNs Live Activity update carrying only non-sensitive ``content-state`` (D25).

    Unknown/unsafe keys (text, titles, message bodies) are refused, never silently copied.
    """
    unknown = set(state) - set(_ALLOWED_LIVE_FIELDS)
    if unknown or not state:
        raise ValueError("live activity state has fields outside the non-sensitive allowlist")
    cleaned: dict[str, object] = {}
    if "running_count" in state:
        count = state["running_count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("running_count must be a non-negative integer")
        cleaned["running_count"] = count
    if "bot_name" in state:
        name = state["bot_name"]
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("bot_name must be a non-empty string up to 80 chars")
        cleaned["bot_name"] = name
    if "status" in state:
        status = state["status"]
        if not isinstance(status, str) or not status.strip() or len(status) > 32:
            raise ValueError("status must be a non-empty string up to 32 chars")
        cleaned["status"] = status
    return {
        "aps": {
            "content-state": cleaned,
            "event": "update",
            "timestamp": int(time.time()),
        },
        "sevn": dict(envelope),
    }


def notification_payload(envelope: Mapping[str, object]) -> dict[str, object]:
    """The D7 APNs notification envelope the edge sends (kept here as the reference)."""
    return {
        "aps": {
            "alert": {"title": "Sevn", "body": "New message"},
            "mutable-content": 1,
        },
        "sevn": dict(envelope),
    }


def push_key_from_settings() -> HostPushKey:
    """Load the host push key using the active settings (used by notification paths)."""
    return push_keys.load_or_create_push(open_backend(Settings.load(), Paths.from_env()))
