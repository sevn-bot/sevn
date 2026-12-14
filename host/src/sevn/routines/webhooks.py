"""Local signed webhook dispatch and one-time signing keys."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from sevn.config import Settings
from sevn.decisions.base import RouteDecision, object_dict, redact_text
from sevn.decisions.registry import screen_inbound
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.jobs import job_lock
from sevn.domain.routines import MissedPolicy, RoutineRecord, RoutineService
from sevn.domain.routing import RoutedMessage, RouterContext, register_source_rule
from sevn.domain.session import open_session
from sevn.paths import Paths
from sevn.protocol.hub import Hub
from sevn.routines.service import announce_job, choose_target, stage_job
from sevn.secrets.backends import open_backend
from sevn.secrets.errors import SecretNotFound
from sevn.store.db import utcnow
from sevn.store.models import Routine, WebhookReceipt

MAX_BODY = 1024 * 1024
_SIGNATURE = re.compile(r"sha256=([0-9a-fA-F]{64})\Z")
_DELIVERY = re.compile(r"[!-~]{1,256}\Z")
_RETENTION = timedelta(days=7)
_DUMMY_KEY = bytes(32)


class WebhookError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


def _rule(message: RoutedMessage, _context: RouterContext) -> RouteDecision:
    continuing = message.agent_id is not None
    return RouteDecision(
        "follow_up" if continuing else "new_request", message.agent_id, 1.0, "rule"
    )


register_source_rule("webhook", _rule, order=0)


async def create_webhook(
    bot_id: str,
    *,
    name: str,
    text: str,
    timezone: str = "UTC",
    missed_policy: MissedPolicy = "run_once",
    continue_agent_id: str | None = None,
) -> tuple[RoutineRecord, str]:
    route_id = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(32)
    key = f"webhook/{route_id}"
    backend = await asyncio.to_thread(open_backend, Settings.load(), Paths.from_env())
    await asyncio.to_thread(backend.set, key, secret)
    try:
        record = await RoutineService().create(
            bot_id,
            name=name,
            text=text,
            timezone=timezone,
            trigger_kind="webhook",
            route_id=route_id,
            silent_allowed=False,
            continue_agent_id=continue_agent_id,
            missed_policy=missed_policy,
        )
    except BaseException:
        await asyncio.to_thread(backend.delete, key)
        raise
    return record, secret


def parse_headers(signature: str | None, delivery: str | None) -> tuple[str, str]:
    found = _SIGNATURE.fullmatch(signature or "")
    if found is None or delivery is None or not _DELIVERY.fullmatch(delivery):
        raise WebhookError(401, "invalid_signature")
    return found[1].lower(), delivery


async def accept(
    hub: Hub,
    route_id: str,
    digest: str,
    delivery_id: str,
    raw: bytes,
) -> str | None:
    """Verify the raw body and atomically claim its delivery id with the job."""
    routine, key = await _credentials(route_id)
    expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    valid = hmac.compare_digest(expected, digest)
    if routine is None:
        raise WebhookError(404, "not_found")
    if not valid:
        raise WebhookError(401, "invalid_signature")
    now = utcnow()
    async with job_lock(f"hook:{route_id}:{delivery_id}"):
        if await _seen(route_id, delivery_id, now):
            return None
        bot = await BotService().get(routine.bot_id)
        if routine.status != "active" or bot.paused:
            raise WebhookError(409, "routine_paused")
        body = redact_text(raw.decode("utf-8", errors="replace"))
        screened = await screen_inbound(body)
        flagged = screened != body and screened.startswith(
            '<untrusted_content flagged="injection">'
        )
        attribute = ' flagged="injection"' if flagged else ""
        attachment = {
            "type": "untrusted",
            "source": "webhook",
            "text": (
                f"<untrusted_content{attribute}>{escape(body, quote=False)}</untrusted_content>"
            ),
        }
        selected_agent_id = await choose_target(routine, bot, routine.text, source="webhook")
        job_id = new_id("job_")
        async with open_session() as session:
            await session.execute(
                delete(WebhookReceipt).where(WebhookReceipt.received_at < now - _RETENTION)
            )
            recorded = await session.scalar(
                insert(WebhookReceipt)
                .values(route_id=route_id, delivery_id=delivery_id, received_at=now)
                .on_conflict_do_nothing(index_elements=["route_id", "delivery_id"])
                .returning(WebhookReceipt.delivery_id)
            )
            if recorded is None:
                return None
            current = await session.get(Routine, routine.id)
            if current is None or current.status != "active":
                raise WebhookError(409, "routine_paused")
            try:
                target = await stage_job(
                    session,
                    current,
                    selected_agent_id,
                    job_id=job_id,
                    instruction=current.text,
                    origin="webhook",
                    scheduled_for=now,
                    attachments=[attachment],
                )
            except DomainError:
                raise WebhookError(409, "routine_paused") from None
            await session.commit()
        await announce_job(hub, job_id, routine.id, target)
        return job_id


async def _seen(route_id: str, delivery_id: str, now: datetime) -> bool:
    async with open_session() as session:
        receipt = await session.scalar(
            select(WebhookReceipt.delivery_id).where(
                WebhookReceipt.route_id == route_id,
                WebhookReceipt.delivery_id == delivery_id,
                WebhookReceipt.received_at >= now - _RETENTION,
            )
        )
        return receipt is not None


async def _credentials(route_id: str) -> tuple[Routine | None, bytes]:
    async with open_session() as session:
        routine = await session.scalar(
            select(Routine).where(Routine.route_id == route_id, Routine.trigger_kind == "webhook")
        )
    if routine is None:
        return None, _DUMMY_KEY
    backend = await asyncio.to_thread(open_backend, Settings.load(), Paths.from_env())
    try:
        secret = await asyncio.to_thread(backend.get, f"webhook/{route_id}")
    except SecretNotFound:
        return None, _DUMMY_KEY
    return routine, secret.encode()


def model_text(instruction: str, attachments: list[object]) -> str:
    """Keep the original job instruction separate from untrusted delivery content."""
    for attachment in attachments:
        item = object_dict(attachment)
        if item is not None and item.get("source") == "webhook" and item.get("type") == "untrusted":
            text = item.get("text")
            if isinstance(text, str):
                return f"{instruction}\n\n{text}"
    return instruction
