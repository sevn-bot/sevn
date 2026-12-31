"""Durable and ephemeral event types (spec §3.0.2)."""

from __future__ import annotations

from dataclasses import dataclass

_DURABLE = (
    "bot.updated",
    "bot.deleted",
    "agent.updated",
    "job.queued",
    "job.started",
    "job.done",
    "turn.started",
    "turn.failover",
    "turn.step",
    "turn.step",
    "turn.context",
    "turn.recall",
    "turn.waiting",
    "turn.finished",
    "message.created",
    "route.decided",
    "route.corrected",
    "pending.created",
    "pending.resolved",
    "memory.changed",
    "routine.run",
    "routine.updated",
    "ui.surface",
    "secret.saved",
    "screen.session",
    "system.ping",
)
_EPHEMERAL = ("turn.delta",)


@dataclass(frozen=True, slots=True)
class EventSpec:
    name: str
    durable: bool


EVENTS: dict[str, EventSpec] = {
    spec.name: spec
    for spec in (
        *(EventSpec(name, durable=True) for name in _DURABLE),
        *(EventSpec(name, durable=False) for name in _EPHEMERAL),
    )
}

# Durable event sequences stay canonical in the outbox. Sessions translate the
# envelope after subscription and on replay, preserving its original sequence.
AGUI_CAP = "agui_events"
AGUI_TEXT_START = "TEXT_MESSAGE_START"
AGUI_TEXT_END = "TEXT_MESSAGE_END"
AGUI_TOOL_START = "TOOL_CALL_START"
AGUI_TOOL_ARGS = "TOOL_CALL_ARGS"
AGUI_TOOL_END = "TOOL_CALL_END"

AGUI_ONLY_TICKS = frozenset(
    {
        AGUI_TEXT_START,
        AGUI_TEXT_END,
        AGUI_TOOL_START,
        AGUI_TOOL_ARGS,
        AGUI_TOOL_END,
    }
)

EVENTS.update(
    {
        name: EventSpec(name, durable)
        for name, durable in (
            ("RUN_STARTED", True),
            ("RUN_FINISHED", True),
            ("STATE_SNAPSHOT", True),
            ("STATE_DELTA", True),
            ("CUSTOM", True),
            ("TEXT_MESSAGE_CONTENT", False),
            *((name, False) for name in sorted(AGUI_ONLY_TICKS)),
        )
    }
)
