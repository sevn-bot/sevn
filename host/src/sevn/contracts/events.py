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
