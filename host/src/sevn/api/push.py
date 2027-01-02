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
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import httpx
from nacl.exceptions import CryptoError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    PushRegisterActivityParams,
    PushRegisterActivityResult,
    PushRegisterParams,
    PushRegisterResult,
)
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
from sevn.store.models import Agent, Bot, Device, PushRegistration

__all__ = [
    "PushDelivery",
    "PushError",
    "build_activity_delivery",
    "build_delivery",
    "clean_live_activity_state",
    "dispatch_live_activity",
    "dispatch_live_activity_all",
    "dispatch_notifications",
    "has_live_activity_tokens",
    "live_activity_payload",
    "live_activity_state",
    "push_signing_message",
    "register",
    "register_activity",
    "send_delivery",
    "sign_push_headers",
]

_HTTP_TIMEOUT_S = 10.0
_ALLOWED_LIVE_FIELDS = ("running_count", "bot_name", "status")
_LIVE_TTL_S = 900
# Live activity updates are coalesced per device; an end event is never throttled.
LIVE_ACTIVITY_MIN_INTERVAL_S = 2.0
_last_live_activity: dict[str, float] = {}


@dataclass
class _PendingLiveActivityUpdate:
    state: dict[str, object]
    priority: int | None


_pending_live_activity: dict[str, _PendingLiveActivityUpdate] = {}
_pending_live_activity_tasks: dict[str, asyncio.Task[None]] = {}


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


async def register_activity(device_id: str, activity_token: str) -> PushRegistration:
    """Store the device's Live Activity push token (plan 0090 D5). Never logs the token."""
    cleaned = activity_token.strip()[:512] if activity_token.strip() else None
    if cleaned is None:
        raise PushError("invalid_params", "activity_token must not be empty")
    now = utcnow()
    async with open_session() as session:
        device = await session.get(Device, device_id)
        if device is None or device.revoked_at is not None:
            raise PushError("not_found", f"device not found: {device_id}")
        row = await session.scalar(
            select(PushRegistration).where(PushRegistration.device_id == device_id)
        )
        if row is None:
            row = PushRegistration(
                id=new_id("push_"),
                device_id=device_id,
                pubkey_x25519=device.pubkey_x25519,
                token=None,
                activity_token=cleaned,
                platform=device.platform or "ios",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            row.activity_token = cleaned
            row.updated_at = now
        await session.commit()
        return row


@method(
    "push.register_activity",
    params=PushRegisterActivityParams,
    result=PushRegisterActivityResult,
    mutating=True,
)
async def push_register_activity(
    ctx: Ctx, params: PushRegisterActivityParams
) -> PushRegisterActivityResult:
    device_id = ctx.device_id
    if device_id is None or device_id == "":
        raise PushError("invalid_params", "activity registration requires a paired device")
    if params.device_id != device_id:
        raise PushError("forbidden", "activity registration is for the authenticated device")
    await register_activity(device_id, params.activity_token)
    return PushRegisterActivityResult(device_id=device_id, registered=True)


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


def clean_live_activity_state(state: Mapping[str, object]) -> dict[str, object]:
    """Validate and copy only the D5 content-state fields (never message text)."""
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
    return cleaned


def live_activity_payload(
    envelope: Mapping[str, object],
    state: Mapping[str, object],
    *,
    event: str = "update",
    now: int | None = None,
    stale_seconds: int = _LIVE_TTL_S,
) -> dict[str, object]:
    """An APNs Live Activity update carrying only non-sensitive ``content-state`` (D25).

    Unknown/unsafe keys (text, titles, message bodies) are refused, never silently copied.
    """
    if event not in {"update", "end"}:
        raise ValueError("live activity event must be update or end")
    if stale_seconds <= 0 or stale_seconds > 86_400:
        raise ValueError("stale_seconds must be positive")
    cleaned = clean_live_activity_state(state)
    timestamp = int(time.time()) if now is None else int(now)
    return {
        "aps": {
            "content-state": cleaned,
            "event": event,
            "timestamp": timestamp,
            "stale-date": timestamp + stale_seconds,
        },
        "sevn": dict(envelope),
    }


def build_activity_delivery(
    *,
    identity: HostIdentity,
    host_key: HostPushKey,
    edge_url: str,
    device_id: str,
    device_pubkey_x25519: str,
    activity_token: str,
    event: str,
    state: Mapping[str, object],
    priority: int | None = None,
    now: int | None = None,
) -> PushDelivery:
    """Seal and sign one Live Activity push request for the edge (plan 0090 D5)."""
    if event not in {"update", "end"}:
        raise ValueError("live activity event must be update or end")
    cleaned = clean_live_activity_state(state)
    chosen = priority if priority is not None else (10 if event == "end" else 5)
    if chosen not in {5, 10}:
        raise ValueError("live activity priority must be 5 or 10")
    if not activity_token.strip():
        raise ValueError("activity_token is required")
    base = edge_url.strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        raise ValueError("edge_url must be an http:// or https:// URL")
    raw_pub = _x25519_public(device_pubkey_x25519)
    ts = int(time.time()) if now is None else int(now)
    envelope = push_keys.build_envelope(
        host_key,
        raw_pub,
        kid=device_id,
        plaintext={"event": event, "content_state": cleaned},
        ts=ts,
    )
    payload: dict[str, object] = {
        "device_id": device_id,
        "kind": "activity",
        "token": activity_token.strip(),
        "activity": {
            "event": event,
            "content_state": cleaned,
            "timestamp": ts,
            "stale_date": ts + _LIVE_TTL_S,
            "priority": chosen,
        },
        "envelope": envelope,
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", **sign_push_headers(identity, body, ts=ts)}
    return PushDelivery(url=f"{base}/v1/push", headers=headers, body=body, envelope=envelope)


async def _clear_activity_tokens(
    device_ids: list[str], *, expected_token: str | None = None
) -> None:
    if not device_ids:
        return
    try:
        async with open_session() as session:
            statement = update(PushRegistration).where(PushRegistration.device_id.in_(device_ids))
            if expected_token is not None:
                # A phone may register a fresh token while the end push is in flight.
                statement = statement.where(PushRegistration.activity_token == expected_token)
            await session.execute(statement.values(activity_token=None))
            await session.commit()
    except SQLAlchemyError:
        logger.warning("live activity token cleanup failed")


async def live_activity_state() -> dict[str, object]:
    """Current non-sensitive host state for device Live Activities (D5)."""
    async with open_session() as session:
        active = list(
            await session.scalars(
                select(Agent)
                .where(Agent.status.in_(("running", "waiting")))
                .order_by(Agent.last_activity_at.desc())
            )
        )
        if active:
            bot = await session.get(Bot, active[0].bot_id)
            bot_name = bot.name if bot is not None else "sevn"
            status = "running" if any(row.status == "running" for row in active) else "waiting"
            count = len(active)
        else:
            bot = await session.scalar(select(Bot).order_by(Bot.created_at).limit(1))
            bot_name = bot.name if bot is not None else "sevn"
            status = "idle"
            count = 0
    return {
        "running_count": count,
        "bot_name": bot_name[:80],
        "status": status,
    }


async def has_live_activity_tokens() -> bool:
    """Whether any active device has registered a Live Activity push token."""
    try:
        async with open_session() as session:
            found = await session.scalar(
                select(PushRegistration.id)
                .join(Device, Device.id == PushRegistration.device_id)
                .where(Device.revoked_at.is_(None))
                .where(PushRegistration.pubkey_x25519.is_not(None))
                .where(PushRegistration.activity_token.is_not(None))
                .limit(1)
            )
    except SQLAlchemyError:
        logger.warning("live activity recipient lookup failed")
        return False
    return found is not None


async def dispatch_live_activity_all(
    hub: Hub,
    *,
    event: str,
    state: Mapping[str, object],
    client: httpx.AsyncClient | None = None,
    now: float | None = None,
) -> int:
    """Send one Live Activity update to every registered device (D5)."""
    if event not in {"update", "end"}:
        raise ValueError("live activity event must be update or end")
    cleaned = clean_live_activity_state(state)
    edge_url = Settings.load().edge.url
    if edge_url is None:
        return 0
    try:
        async with open_session() as session:
            device_ids = list(
                await session.scalars(
                    select(PushRegistration.device_id)
                    .join(Device, Device.id == PushRegistration.device_id)
                    .where(Device.revoked_at.is_(None))
                    .where(PushRegistration.pubkey_x25519.is_not(None))
                    .where(PushRegistration.activity_token.is_not(None))
                )
            )
    except SQLAlchemyError:
        logger.warning("live activity recipient lookup failed")
        return 0
    if not device_ids:
        return 0
    own_client = client is None
    caller = client if client is not None else httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S)
    delivered = 0
    try:
        for device_id in device_ids:
            try:
                delivered += await dispatch_live_activity(
                    hub,
                    device_id=device_id,
                    event=event,
                    state=cleaned,
                    client=caller,
                    now=now,
                )
            except (
                SQLAlchemyError,
                OSError,
                httpx.HTTPError,
                SecretsBackendError,
                PushError,
                ValueError,
                CryptoError,
            ) as exc:
                logger.warning("live activity delivery failed: {error}", error=type(exc).__name__)
    finally:
        if own_client:
            await caller.aclose()
    return delivered


def _clear_pending_live_activity(device_id: str, *, cancel: bool = True) -> None:
    _pending_live_activity.pop(device_id, None)
    task = _pending_live_activity_tasks.pop(device_id, None)
    if cancel and task is not None and not task.done():
        try:
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
        except RuntimeError:
            pass


async def _flush_pending_live_activity(hub: Hub, device_id: str, delay: float) -> None:
    """Send the latest coalesced update after the throttle window expires."""
    try:
        with suppress(Exception):
            await asyncio.sleep(max(0.0, delay))
            pending = _pending_live_activity.pop(device_id, None)
            if pending is None:
                return
            current = asyncio.current_task()
            if _pending_live_activity_tasks.get(device_id) is current:
                _pending_live_activity_tasks.pop(device_id, None)
            await dispatch_live_activity(
                hub,
                device_id=device_id,
                event="update",
                state=pending.state,
                priority=pending.priority,
            )
    finally:
        current = asyncio.current_task()
        if _pending_live_activity_tasks.get(device_id) is current:
            _pending_live_activity_tasks.pop(device_id, None)


async def dispatch_live_activity(
    hub: Hub,
    *,
    device_id: str,
    event: str,
    state: Mapping[str, object],
    priority: int | None = None,
    client: httpx.AsyncClient | None = None,
    now: float | None = None,
) -> int:
    """Send one Live Activity update to a device that registered an activity token (D5)."""
    edge_url = Settings.load().edge.url
    if edge_url is None:
        return 0
    monotonic_now = time.monotonic() if now is None else now
    if event == "update":
        last = _last_live_activity.get(device_id)
        if last is not None and monotonic_now - last < LIVE_ACTIVITY_MIN_INTERVAL_S:
            _pending_live_activity[device_id] = _PendingLiveActivityUpdate(
                state=dict(state),
                priority=priority,
            )
            task = _pending_live_activity_tasks.get(device_id)
            if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
                _pending_live_activity_tasks[device_id] = asyncio.create_task(
                    _flush_pending_live_activity(
                        hub,
                        device_id,
                        LIVE_ACTIVITY_MIN_INTERVAL_S - (monotonic_now - last),
                    )
                )
            return 0
        _clear_pending_live_activity(device_id)
        _last_live_activity[device_id] = monotonic_now
    elif event == "end":
        _clear_pending_live_activity(device_id)
        _last_live_activity.pop(device_id, None)
    try:
        async with open_session() as session:
            row = await session.scalar(
                select(PushRegistration)
                .join(Device, Device.id == PushRegistration.device_id)
                .where(PushRegistration.device_id == device_id)
                .where(Device.revoked_at.is_(None))
            )
    except SQLAlchemyError:
        logger.warning("live activity lookup failed")
        return 0
    if (
        row is None
        or not isinstance(row.pubkey_x25519, str)
        or not row.pubkey_x25519
        or not isinstance(row.activity_token, str)
        or not row.activity_token
    ):
        return 0
    activity_token = row.activity_token
    try:
        host_key = await asyncio.to_thread(push_key_from_settings)
        delivery = build_activity_delivery(
            identity=hub.identity,
            host_key=host_key,
            edge_url=edge_url,
            device_id=device_id,
            device_pubkey_x25519=row.pubkey_x25519,
            activity_token=activity_token,
            event=event,
            state=state,
            priority=priority,
        )
    except (OSError, SecretsBackendError, PushError, ValueError, CryptoError):
        return 0
    own_client = client is None
    caller = client if client is not None else httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S)
    try:
        status = await send_delivery(delivery, client=caller)
    except (httpx.HTTPError, OSError):
        logger.warning("live activity delivery failed")
        return 0
    finally:
        if own_client:
            await caller.aclose()
    # Only a delivered end or a definitive APNs 410 retires the token; 400/404 can be a
    # configuration/payload error, and a transient 5xx end must keep it for retry.
    invalid_token = status == 410
    delivered_end = event == "end" and 200 <= status < 300
    if invalid_token or delivered_end:
        await _clear_activity_tokens([device_id], expected_token=activity_token)
        _last_live_activity.pop(device_id, None)
        _clear_pending_live_activity(device_id)
    if 200 <= status < 300:
        return 1
    logger.warning("live activity delivery failed: {error}", error=status)
    return 0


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
