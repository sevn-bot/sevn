"""Host-authored A2UI forms for bot creation approvals."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.errors import JsonObject
from sevn.contracts.kinds import RuntimeName
from sevn.domain.errors import DomainError
from sevn.genui.catalog import SEVN_CATALOG_ID
from sevn.genui.surfaces import BOT_REVIEW_PREFIX, stage_surface
from sevn.protocol.errors import scope_allows
from sevn.protocol.registry import Ctx
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, PendingRequest, UiSurface
from sevn.tools.bot_profiles import answer_creation


class ReviewEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    title: str = Field(default="", max_length=500)
    scope: str = Field(default="", max_length=4000)
    runtime: RuntimeName | None = None
    model: str | None = Field(default=None, max_length=300)
    skills: list[str] = Field(default_factory=list, max_length=128)


def review_messages(surface_id: str, profile: JsonObject) -> list[JsonObject]:
    fields: JsonObject = {
        key: profile[key]
        for key in ("name", "title", "scope", "runtime", "model")
        if profile.get(key)
    }
    card: JsonObject = {
        "id": "root",
        "component": "sevn.ApprovalCard",
        "title": "Review proposed bot",
        "profile": fields,
    }
    return [
        {
            "version": "v0.9",
            "createSurface": {"surfaceId": surface_id, "catalogId": SEVN_CATALOG_ID},
        },
        {"version": "v0.9", "updateComponents": {"surfaceId": surface_id, "components": [card]}},
    ]


async def decide_review(
    ctx: Ctx,
    pending_id: str,
    decision: str,
    make_result: Callable[[int], Mapping[str, object]],
    *,
    surface_id: str | None = None,
    data: JsonObject | None = None,
) -> int | None:
    if surface_id is not None and not scope_allows(ctx.scope, "owner"):
        raise DomainError("forbidden", "bot review requires an owner")
    if decision not in ("approve", "deny") or (decision == "deny" and data):
        raise DomainError("invalid_params", "bot review takes approve or deny")
    try:
        # Empty optional inputs use the creator's defaults.
        clean: JsonObject = dict(data or {})
        for key in ("runtime", "model"):
            if clean.get(key) == "":
                clean[key] = None
        edits = ReviewEdits.model_validate(clean)
        if "name" in clean and edits.name is None:
            raise ValueError
    except ValueError:
        raise DomainError("invalid_params", "invalid bot profile edits") from None
    if edits.model is not None:
        from sevn.api.bots import validate_model

        validate_model(edits.model)
    events: list[Event] = []
    resolved_seq: int | None = None

    async def finish(session: AsyncSession, pending: PendingRequest) -> None:
        nonlocal resolved_seq
        associated = pending.payload.get("surface_id")
        if surface_id is not None and associated != surface_id:
            raise DomainError("not_found", "bot review not found")
        if isinstance(associated, str):
            surface = await session.get(UiSurface, associated)
            agent = await session.get(Agent, pending.agent_id)
            if (
                associated != BOT_REVIEW_PREFIX + pending.id
                or surface is None
                or surface.agent_id != pending.agent_id
                or agent is None
                or agent.bot_id != pending.payload.get("creator_id")
            ):
                raise DomainError("not_found", "bot review not found")
            _, updates = await stage_surface(
                session,
                surface_id=associated,
                turn_id=pending.turn_id,
                agent_id=pending.agent_id,
                messages=[{"version": "v0.9", "deleteSurface": {"surfaceId": associated}}],
            )
            events.extend(updates)
        event = Event(
            type="pending.resolved",
            entity=pending.id,
            payload={
                "pending_id": pending.id,
                "agent_id": pending.agent_id,
                "turn_id": pending.turn_id,
                "status": "resolved",
            },
            created_at=utcnow(),
        )
        session.add(event)
        await session.flush()
        resolved_seq = event.seq
        ctx.hub.stage_op_result(session, make_result(event.seq))
        events.append(event)

    async def publish_review() -> None:
        for event in events:
            await ctx.hub.relay(event)

    changes = edits.model_dump(exclude_unset=True, exclude={"skills"})
    handled = await answer_creation(
        pending_id,
        decision,
        edits=changes,
        skills=edits.skills,
        finish=finish,
        publish_review=publish_review,
    )
    if not handled and surface_id is not None:
        raise DomainError("not_found", "bot review not found")
    return resolved_seq
