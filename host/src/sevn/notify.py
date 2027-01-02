"""Host-local notification priorities for finished work."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from sevn.api.push import dispatch_notifications
from sevn.decisions.base import redact_text
from sevn.decisions.jev import score_value
from sevn.log import logger
from sevn.protocol.hub import Hub

type Priority = Literal["silent", "normal", "urgent"]
type Judge = Callable[[str], Awaitable[Priority]]

_push_tasks: set[asyncio.Task[None]] = set()


def _push_task_done(task: asyncio.Task[None]) -> None:
    _push_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.opt(exception=exc).error("push notification dispatch failed")


async def _dispatch_push(
    hub: Hub,
    *,
    bot_id: str,
    agent_id: str,
    title: str,
    body: str,
    seq: int,
) -> None:
    await dispatch_notifications(
        hub,
        bot_id=bot_id,
        agent_id=agent_id,
        title=title,
        body=body,
        seq=seq,
    )


async def flush_push_dispatches() -> None:
    """Wait for queued background push dispatches (used by shutdown and tests)."""
    while _push_tasks:
        await asyncio.gather(*list(_push_tasks), return_exceptions=True)


async def priority_for(body: str) -> Priority:
    scored = await score_value(
        "notify.priority",
        "How urgently should this result notify the owner?",
        ("Silent: no action or change", "Normal: worth reading", "Urgent: immediate attention"),
        body,
    )
    if scored is None:
        return "normal"
    if scored < 0.5:
        return "silent"
    return "urgent" if scored >= 1.5 else "normal"


async def publish_turn_notification(
    hub: Hub,
    *,
    bot_id: str,
    agent_id: str,
    title: str,
    body: str,
    enabled: bool,
    silent: bool,
    judge: Judge = priority_for,
    failed_routine: bool = False,
) -> None:
    if not enabled or silent:
        return
    safe_title = redact_text(title)[:80]
    safe_body = redact_text(body)[:280]
    value = await judge(safe_body)
    if value == "silent" and failed_routine:
        value = "normal"
    if value == "silent":
        return
    event = await hub.emit(
        "notify",
        agent_id,
        {
            "bot_id": bot_id,
            "agent_id": agent_id,
            "title": safe_title,
            "body": safe_body,
            "priority": value,
        },
    )
    task = asyncio.create_task(
        _dispatch_push(
            hub,
            bot_id=bot_id,
            agent_id=agent_id,
            title=safe_title,
            body=safe_body,
            seq=event.seq,
        )
    )
    _push_tasks.add(task)
    task.add_done_callback(_push_task_done)
