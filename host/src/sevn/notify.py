"""Host-local notification priorities for finished work."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from sevn.api.push import dispatch_notifications
from sevn.decisions.base import redact_text
from sevn.decisions.jev import score_value
from sevn.protocol.hub import Hub

type Priority = Literal["silent", "normal", "urgent"]
type Judge = Callable[[str], Awaitable[Priority]]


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
    await dispatch_notifications(
        hub,
        bot_id=bot_id,
        agent_id=agent_id,
        title=safe_title,
        body=safe_body,
        seq=event.seq,
    )
