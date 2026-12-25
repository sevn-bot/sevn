"""Notification events are limited to enabled, useful outcomes."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize(
    ("enabled", "silent", "priority", "delivered"),
    [
        (True, False, "urgent", "urgent"),
        (True, False, "normal", "normal"),
        (True, False, "silent", None),
        (True, True, "urgent", None),
        (False, False, "urgent", None),
    ],
)
async def test_priority_event_and_silent_suppression(
    enabled: bool,
    silent: bool,
    priority: str,
    delivered: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notify = import_module("sevn.notify")
    hub = AsyncMock()
    hub.emit.return_value = SimpleNamespace(seq=42)
    push = AsyncMock(return_value=1)
    monkeypatch.setattr(notify, "dispatch_notifications", push)
    judge = AsyncMock(return_value=priority)
    await notify.publish_turn_notification(
        hub,
        bot_id="bot_fixture",
        agent_id="agent_fixture",
        title="Routine check",
        body="Done.",
        enabled=enabled,
        silent=silent,
        judge=judge,
    )
    await notify.flush_push_dispatches()
    if delivered is None:
        hub.emit.assert_not_awaited()
        push.assert_not_awaited()
    else:
        hub.emit.assert_awaited_once_with(
            "notify",
            "agent_fixture",
            {
                "bot_id": "bot_fixture",
                "agent_id": "agent_fixture",
                "title": "Routine check",
                "body": "Done.",
                "priority": delivered,
            },
        )
        push.assert_awaited_once_with(
            hub,
            bot_id="bot_fixture",
            agent_id="agent_fixture",
            title="Routine check",
            body="Done.",
            seq=42,
        )
