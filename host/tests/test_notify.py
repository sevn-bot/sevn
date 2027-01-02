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


async def test_live_activity_state_error_does_not_escape_event_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notify = import_module("sevn.notify")
    monkeypatch.setattr(notify, "_live_activity_tail", None)
    monkeypatch.setattr(
        notify,
        "Settings",
        SimpleNamespace(
            load=lambda: SimpleNamespace(edge=SimpleNamespace(url="https://edge.example"))
        ),
    )
    monkeypatch.setattr(notify, "has_live_activity_tokens", AsyncMock(return_value=True))
    lookup = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(notify, "live_activity_state", lookup)
    dispatch = AsyncMock(return_value=1)
    monkeypatch.setattr(notify, "dispatch_live_activity_all", dispatch)
    await notify.schedule_live_activity_update(AsyncMock(), "turn.started")
    lookup.assert_awaited_once()
    dispatch.assert_not_awaited()


async def test_live_activity_skips_state_lookup_without_edge_or_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notify = import_module("sevn.notify")
    monkeypatch.setattr(notify, "_live_activity_tail", None)
    lookup = AsyncMock(side_effect=AssertionError("state must not be queried"))
    monkeypatch.setattr(notify, "live_activity_state", lookup)
    tokens = AsyncMock(return_value=True)
    monkeypatch.setattr(notify, "has_live_activity_tokens", tokens)
    monkeypatch.setattr(
        notify,
        "Settings",
        SimpleNamespace(load=lambda: SimpleNamespace(edge=SimpleNamespace(url=None))),
    )
    await notify.schedule_live_activity_update(AsyncMock(), "turn.started")
    lookup.assert_not_awaited()
    tokens.assert_not_awaited()

    monkeypatch.setattr(
        notify,
        "Settings",
        SimpleNamespace(
            load=lambda: SimpleNamespace(edge=SimpleNamespace(url="https://edge.example"))
        ),
    )
    monkeypatch.setattr(notify, "has_live_activity_tokens", AsyncMock(return_value=False))
    await notify.schedule_live_activity_update(AsyncMock(), "turn.started")
    lookup.assert_not_awaited()
