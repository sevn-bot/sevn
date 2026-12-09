"""Notification events are limited to enabled, useful outcomes."""

from importlib import import_module
from unittest.mock import AsyncMock

import pytest


@pytest.mark.xfail(strict=False, reason="green after W3: priorities and silent suppression")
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
) -> None:
    notify = import_module("sevn.notify")
    hub = AsyncMock()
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
    if delivered is None:
        hub.emit.assert_not_awaited()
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
