"""One-time pairing tickets and ``pair.complete`` (plan 0055 D1).

A ticket is 32 random bytes (base64url) with an 8-character Crockford short code;
both are one credential and either use spends it. Only SHA-256 digests of the
ticket and of the code are stored. A ticket lives 10 minutes and is bound to this
host's id.

Only the short code can be guessed, so only it is rate limited. ``pair.complete``
is reachable before authentication, so a limit on the full ticket would let anyone
who can reach the port lock the owner out. A wrong code counts against every
unexpired ticket's code, which stops working after 5 failures, and 20 failures in a
rolling hour refuse every code on the host until the hour has passed. A valid full
ticket (the QR code or link) still pairs after that, and a wrong one counts for
nothing.

All time reads go through this module's ``utcnow`` so tests can move the clock.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import urlencode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import HttpSettings
from sevn.contracts.errors import ErrorCode, ProtocolError
from sevn.contracts.frames import PairComplete, Paired
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.identity import pair_edge
from sevn.identity.devices import PLATFORM_LIMIT, clean_name
from sevn.identity.handshake import b64u, unb64u
from sevn.identity.keys import HostIdentity
from sevn.identity.push_keys import validate_public_key
from sevn.log import logger
from sevn.protocol.errors import Scope
from sevn.secrets.errors import SecretBackendReadOnly, SecretNotFound, SecretsBackendError
from sevn.store.db import utcnow
from sevn.store.models import Device, PairingAttempt, PairingTicket, PushRegistration

__all__ = [
    "CROCKFORD",
    "TICKET_TTL",
    "EdgePairing",
    "PairingError",
    "Ticket",
    "complete",
    "complete_edge",
    "confirm_edge",
    "default_direct_url",
    "pair_uri",
    "recover_pending_edges",
    "rollback_edge",
    "start",
    "utcnow",
]

TICKET_TTL = timedelta(minutes=10)
TICKET_FAILURES = 5
HOST_FAILURES_PER_HOUR = 20
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH = 8
_CODE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{8}$")
_WINDOW = timedelta(hours=1)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_BAD_TICKET = "invalid pairing ticket"
_RATE_LIMITED = "too many pairing attempts"
# Edge pairing commits before the edge confirms delivery; this marker row (in the existing
# pairing_attempts table, ok=True so it never counts as a failure) records the delivery
# until pair.delivered arrives, so a host crash or restart can roll it back.
_PENDING_EDGE_PREFIX = "edge-pending:"
# Accepted edge request nonces are remembered per ticket until that ticket expires, so a
# replayed hello cannot pair again after a rollback or after delivery.
_EDGE_NONCE_PREFIX = "edge-nonce:"


def _pending_edge_id(ticket_id: str, device_id: str) -> str:
    return f"{_PENDING_EDGE_PREFIX}{ticket_id}:{device_id}"


def _parse_pending_edge(value: str) -> tuple[str, str] | None:
    if not value.startswith(_PENDING_EDGE_PREFIX):
        return None
    rest = value[len(_PENDING_EDGE_PREFIX) :]
    ticket_id, sep, device_id = rest.partition(":")
    if not sep or not ticket_id or not device_id:
        return None
    return ticket_id, device_id


def _edge_nonce_id(ticket_id: str, nonce_b64: str) -> str:
    return f"{_EDGE_NONCE_PREFIX}{ticket_id}:{nonce_b64}"


def _parse_edge_nonce(value: str) -> tuple[str, str] | None:
    if not value.startswith(_EDGE_NONCE_PREFIX):
        return None
    rest = value[len(_EDGE_NONCE_PREFIX) :]
    ticket_id, sep, nonce_b64 = rest.partition(":")
    if not sep or not ticket_id or not nonce_b64:
        return None
    return ticket_id, nonce_b64


async def _cleanup_edge_nonces(session: AsyncSession, now: datetime) -> None:
    markers = list(
        await session.scalars(
            select(PairingAttempt.id)
            .where(PairingAttempt.id.like(f"{_EDGE_NONCE_PREFIX}%"))
            .where(PairingAttempt.ok.is_(True))
        )
    )
    for marker in markers:
        parsed = _parse_edge_nonce(marker)
        if parsed is None:
            continue
        ticket_id, _ = parsed
        expires_at = await session.scalar(
            select(PairingTicket.expires_at).where(PairingTicket.id == ticket_id)
        )
        if expires_at is None or expires_at <= now:
            await session.execute(delete(PairingAttempt).where(PairingAttempt.id == marker))


class PairingError(ProtocolError):
    """A refused pairing step. Every ticket failure has the same message."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(code, message)


@dataclass(frozen=True, slots=True)
class EdgePairing:
    """A sealed edge pairing response plus the rows a refused delivery rolls back."""

    paired: Paired
    ct: str
    sig: str
    ticket_id: str


@dataclass(frozen=True, slots=True)
class Ticket:
    """A fresh ticket. The only place the ticket and code exist in clear."""

    ticket: str
    short_code: str
    qr_uri: str
    expires_at: datetime
    scope: Scope

    def __repr__(self) -> str:
        return f"Ticket(scope={self.scope!r}, expires_at={self.expires_at.isoformat()})"


async def start(
    *,
    identity: HostIdentity,
    http: HttpSettings,
    scope: Scope = "member",
    name: str | None = None,
    direct_url: str | None = None,
    edge_url: str | None = None,
    public_mode: bool = False,
) -> Ticket:
    """Mint a ticket. Who may mint which scope is the caller's check."""
    ticket = secrets.token_urlsafe(32)
    code = "".join(secrets.choice(CROCKFORD) for _ in range(_CODE_LENGTH))
    now = utcnow()
    expires_at = now + TICKET_TTL
    label = None if name is None else clean_name(name) or None
    async with open_session() as session:
        await _cleanup_edge_nonces(session, now)
        session.add(
            PairingTicket(
                id=new_id("ptk_"),
                host_id=identity.host_id,
                ticket_hash=_digest(ticket),
                code_hash=_digest(code),
                scope=scope,
                name=label,
                created_at=now,
                expires_at=expires_at,
                used_at=None,
                failures=0,
            )
        )
        await session.commit()
    logger.info("pairing ticket issued for scope {}", scope)
    direct = (
        direct_url
        if direct_url is not None
        else (None if public_mode else default_direct_url(http))
    )
    return Ticket(
        ticket=ticket,
        short_code=code,
        qr_uri=pair_uri(identity, ticket, direct, edge_url),
        expires_at=expires_at,
        scope=scope,
    )


def pair_uri(
    identity: HostIdentity, ticket: str, direct_url: str | None, edge_url: str | None = None
) -> str:
    """``sevn://pair?h=<host_id>&k=<host_pubkey_fp>&t=<ticket>[&d=<direct_url>][&e=<edge_url>]``."""
    query: list[tuple[str, str]] = [
        ("h", identity.host_id),
        ("k", identity.host_pubkey_fp),
        ("t", ticket),
    ]
    if direct_url:
        query.append(("d", direct_url))
    if edge_url:
        query.append(("e", edge_url.rstrip("/")))
    return "sevn://pair?" + urlencode(query)


def default_direct_url(http: HttpSettings) -> str | None:
    """The first non-loopback allowed host (config, then ``SEVN_ALLOWED_HOSTS``) as a URL.

    ``wss://`` when ``http.public_scheme = "https"`` (``tailscale serve``), else ``ws://``.
    """
    scheme = "wss" if http.public_scheme == "https" else "ws"
    for cleaned in http.merged_allowed_hosts():
        if _host_part(cleaned).lower() in _LOOPBACK_HOSTS:
            continue
        return f"{scheme}://{cleaned}/ws"
    return None


async def complete(frame: PairComplete, *, identity: HostIdentity) -> Paired:
    """Spend the ticket and store the device. Raises ``PairingError`` on refusal."""
    now = utcnow()
    is_code = _CODE.fullmatch(frame.ticket.strip().upper()) is not None
    async with open_session() as session:
        await _cleanup_edge_nonces(session, now)
        # A pending edge pairing keeps its marker until it is confirmed or rolled back.
        stale = (
            delete(PairingAttempt)
            .where(PairingAttempt.created_at < now - _WINDOW)
            .where(PairingAttempt.id.not_like(f"{_PENDING_EDGE_PREFIX}%"))
        )
        await session.execute(stale)
        if is_code and await _recent_failures(session, now) >= HOST_FAILURES_PER_HOUR:
            await session.commit()
            logger.warning("pairing refused: host attempt limit reached")
            raise PairingError("rate_limited", _RATE_LIMITED)
        device_fields = _validate_device_fields(
            frame.device_pubkey_ed25519,
            frame.device_pubkey_x25519,
            frame.device_name,
            frame.platform,
        )
        row = await _find(session, frame.ticket, identity.host_id, now)
        stored = (
            await _claim_and_store(session, row, device_fields, now) if row is not None else None
        )
        if stored is None:
            if is_code:
                await _record_failure(session, identity.host_id, now)
            await session.commit()
            logger.warning("pairing refused: invalid ticket")
            raise PairingError("unauthorized", _BAD_TICKET)
        await session.commit()
    device_id, scope = stored
    paired = await _paired_for(identity, device_id, scope)
    logger.info("device {} paired with scope {}", device_id, scope)
    return paired


async def complete_edge(hello: object, *, identity: HostIdentity) -> EdgePairing | None:
    """Complete pairing from a sealed ``pair.hello`` frame; every refusal returns ``None``."""
    if not isinstance(hello, Mapping):
        return None
    frame = cast("Mapping[str, object]", hello)
    pair_id = frame.get("pair_id")
    if not isinstance(pair_id, str) or not pair_id or not pair_id.isascii():
        return None
    now = utcnow()
    async with open_session() as session:
        await _cleanup_edge_nonces(session, now)
        rows = await session.scalars(
            select(PairingTicket)
            .where(PairingTicket.host_id == identity.host_id)
            .where(PairingTicket.used_at.is_(None))
            .where(PairingTicket.expires_at > now)
            .order_by(PairingTicket.created_at.desc())
        )
        selected: PairingTicket | None = None
        digest: bytes | None = None
        for row in rows:
            try:
                candidate = bytes.fromhex(row.ticket_hash)
            except ValueError:
                continue
            if len(candidate) != 32:
                continue
            keys = pair_edge.derive_keys(candidate, identity.host_id)
            if secrets.compare_digest(pair_id, keys.pair_id):
                selected = row
                digest = candidate
                break
        if selected is None or digest is None:
            return None
        opened = pair_edge.open_request(frame, digest, identity.host_id)
        if opened is None:
            return None
        # Only the GCM nonce is authenticated here: an edge that changes the other bytes
        # still replays the same request, so they must not make it look new.
        nonce_marker = _edge_nonce_id(
            selected.id, pair_edge.b64u(opened.nonce_bytes[: pair_edge.REQUEST_GCM_NONCE_BYTES])
        )
        if (
            await session.scalar(select(PairingAttempt.id).where(PairingAttempt.id == nonce_marker))
            is not None
        ):
            return None
        try:
            device_fields = _validate_device_fields(
                opened.fields["device_pubkey_ed25519"],
                opened.fields.get("device_pubkey_x25519"),
                opened.fields["device_name"],
                opened.fields["platform"],
            )
        except (PairingError, KeyError):
            return None
        stored = await _claim_and_store(session, selected, device_fields, now)
        if stored is None:
            return None
        session.add(
            PairingAttempt(id=_pending_edge_id(selected.id, stored[0]), ok=True, created_at=now)
        )
        session.add(PairingAttempt(id=nonce_marker, ok=True, created_at=now))
        await session.commit()
    device_id, scope = stored
    paired = await _paired_for(identity, device_id, scope)
    sealed = pair_edge.seal_response(
        digest,
        identity,
        opened.nonce_b64,
        paired.model_dump(mode="json", exclude_none=True),
    )
    logger.info("edge device {} paired with scope {}", device_id, scope)
    return EdgePairing(paired=paired, ct=sealed.ct, sig=sealed.sig, ticket_id=selected.id)


async def _rollback_edge_rows(
    session: AsyncSession, device_id: str, ticket_id: str, identity: HostIdentity
) -> bool:
    """Undo one unconfirmed pairing; ``False`` when there was nothing to undo.

    Only the pending marker proves this pairing still owns the ticket, so without it nothing
    changes. A device that already authenticated (``last_seen`` set) did receive its response:
    it keeps its row and the ticket stays used. Deleting the marker first takes SQLite's write
    lock, so ``last_seen`` cannot change before the commit.
    """
    marker = cast(
        "CursorResult[Any]",
        await session.execute(
            delete(PairingAttempt).where(
                PairingAttempt.id == _pending_edge_id(ticket_id, device_id)
            )
        ),
    )
    if marker.rowcount != 1:
        return False
    undelivered = await session.scalar(
        select(Device.id).where(Device.id == device_id).where(Device.last_seen.is_(None))
    )
    if undelivered is None:
        return False
    await session.execute(delete(PushRegistration).where(PushRegistration.device_id == device_id))
    await session.execute(delete(Device).where(Device.id == device_id))
    await session.execute(
        update(PairingTicket)
        .where(PairingTicket.id == ticket_id)
        .where(PairingTicket.host_id == identity.host_id)
        .values(used_at=None)
    )
    return True


async def rollback_edge(device_id: str, ticket_id: str, *, identity: HostIdentity) -> bool:
    """Undo an edge pairing whose sealed response never reached the device.

    Returns ``False`` when the pairing was already settled or the device has connected.
    """
    async with open_session() as session:
        rolled_back = await _rollback_edge_rows(session, device_id, ticket_id, identity)
        await session.commit()
    return rolled_back


async def confirm_edge(device_id: str, ticket_id: str, *, identity: HostIdentity) -> bool:
    """Delete the pending-delivery marker after the edge delivered the sealed response."""
    async with open_session() as session:
        ticket = await session.scalar(
            select(PairingTicket.id)
            .where(PairingTicket.id == ticket_id)
            .where(PairingTicket.host_id == identity.host_id)
        )
        if ticket is None:
            return False
        result = cast(
            "CursorResult[Any]",
            await session.execute(
                delete(PairingAttempt).where(
                    PairingAttempt.id == _pending_edge_id(ticket_id, device_id)
                )
            ),
        )
        await session.commit()
    return result.rowcount == 1


async def recover_pending_edges(*, identity: HostIdentity) -> int:
    """Roll back unconfirmed edge pairings left by a crash or restart.

    A device that already authenticated (last_seen set) is kept; only its stale pending
    marker is cleared. Accepted request nonces stay remembered until their ticket expires.
    """
    now = utcnow()
    recovered = 0
    async with open_session() as session:
        markers = list(
            await session.scalars(
                select(PairingAttempt.id)
                .where(PairingAttempt.id.like(f"{_PENDING_EDGE_PREFIX}%"))
                .where(PairingAttempt.ok.is_(True))
            )
        )
        for marker in markers:
            parsed = _parse_pending_edge(marker)
            if parsed is None:
                continue
            ticket_id, device_id = parsed
            if await _rollback_edge_rows(session, device_id, ticket_id, identity):
                recovered += 1
        await _cleanup_edge_nonces(session, now)
        await session.commit()
    return recovered


def _validate_device_fields(
    device_pubkey_ed25519: str,
    device_pubkey_x25519: str | None,
    device_name: object,
    platform: object,
) -> tuple[bytes, bytes | None, str, str]:
    pubkey = _device_key(device_pubkey_ed25519)
    pubkey_x = _device_x25519(device_pubkey_x25519) if device_pubkey_x25519 is not None else None
    name = clean_name(device_name) if isinstance(device_name, str) else ""
    platform_name = clean_name(platform, limit=PLATFORM_LIMIT) if isinstance(platform, str) else ""
    return pubkey, pubkey_x, name, platform_name


async def _claim_and_store(
    session: AsyncSession,
    row: PairingTicket,
    device_fields: tuple[bytes, bytes | None, str, str],
    now: datetime,
) -> tuple[str, Scope] | None:
    """Atomically claim one ticket row and store its device (shared by both paths)."""
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            update(PairingTicket)
            .where(PairingTicket.id == row.id)
            .where(PairingTicket.used_at.is_(None))
            .values(used_at=now)
        ),
    )
    if result.rowcount != 1:
        return None
    pubkey, pubkey_x, requested_name, requested_platform = device_fields
    scope = cast("Scope", row.scope)
    device = Device(
        id=new_id("dev_"),
        name=row.name or requested_name or "Device",
        platform=requested_platform or "unknown",
        pubkey_ed25519=b64u(pubkey),
        # Plan 0080 D2/D7: the device's independent X25519 push key for this host.
        pubkey_x25519=b64u(pubkey_x) if pubkey_x is not None else None,
        scope=scope,
        created_at=now,
        last_seen=None,
        revoked_at=None,
    )
    session.add(device)
    if pubkey_x is not None:
        session.add(
            PushRegistration(
                id=new_id("push_"),
                device_id=device.id,
                pubkey_x25519=b64u(pubkey_x),
                token=None,
                platform=requested_platform or "unknown",
                created_at=now,
                updated_at=now,
            )
        )
    session.add(PairingAttempt(id=new_id("pat_"), ok=True, created_at=now))
    return device.id, scope


async def _paired_for(identity: HostIdentity, device_id: str, scope: Scope) -> Paired:
    push_pubkey = await asyncio.to_thread(_host_push_pubkey)
    return Paired(
        t="paired",
        device_id=device_id,
        host_id=identity.host_id,
        host_pubkey=b64u(identity.public_key),
        scope=scope,
        host_push_pubkey=push_pubkey,
    )


def _host_push_pubkey() -> str | None:
    """The host X25519 push pubkey for the paired frame; None when unavailable."""
    try:
        from sevn.config import Settings
        from sevn.identity import push_keys
        from sevn.paths import Paths
        from sevn.secrets.backends import open_backend

        key = push_keys.load_or_create_push(open_backend(Settings.load(), Paths.from_env()))
        return key.public_b64
    except (OSError, ValueError, SecretsBackendError, SecretNotFound, SecretBackendReadOnly):
        logger.warning("could not load the host push key during pairing")
        return None


async def _find(
    session: AsyncSession, presented: str, host_id: str, now: datetime
) -> PairingTicket | None:
    value = presented.strip()
    code = value.upper()
    query = (
        select(PairingTicket)
        .where(PairingTicket.host_id == host_id)
        .where(PairingTicket.used_at.is_(None))
        .order_by(PairingTicket.created_at.desc())
    )
    if _CODE.fullmatch(code):
        query = query.where(
            PairingTicket.code_hash == _digest(code),
            PairingTicket.failures < TICKET_FAILURES,
        )
    else:
        query = query.where(PairingTicket.ticket_hash == _digest(value))
    rows = await session.scalars(query)
    for row in rows:
        if row.expires_at > now:
            return row
    return None


async def _recent_failures(session: AsyncSession, now: datetime) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(PairingAttempt)
        .where(PairingAttempt.ok.is_(False))
        .where(PairingAttempt.created_at > now - _WINDOW)
    )
    return int(count or 0)


async def _record_failure(session: AsyncSession, host_id: str, now: datetime) -> None:
    session.add(PairingAttempt(id=new_id("pat_"), ok=False, created_at=now))
    await session.execute(
        update(PairingTicket)
        .where(PairingTicket.host_id == host_id)
        .where(PairingTicket.used_at.is_(None))
        .where(PairingTicket.expires_at > now)
        .values(failures=PairingTicket.failures + 1)
    )


def _device_key(encoded: str) -> bytes:
    try:
        raw = unb64u(encoded)
        Ed25519PublicKey.from_public_bytes(raw)
    except ValueError as exc:
        raise PairingError("invalid_params", "invalid device key") from exc
    return raw


def _device_x25519(encoded: str) -> bytes:
    try:
        raw = unb64u(encoded)
        validate_public_key(raw)
    except ValueError as exc:
        raise PairingError("invalid_params", "invalid x25519 key") from exc
    return raw


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _host_part(entry: str) -> str:
    if entry.startswith("["):
        end = entry.find("]")
        return entry if end == -1 else entry[: end + 1]
    if entry.count(":") == 1:
        return entry.split(":", 1)[0]
    return entry
