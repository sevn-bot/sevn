"""The owner card a bot's first device call raises, and its answer (plan 0085 D3).

A call without a live grant asks "Let <bot> use <device>'s <cap>?" with three
options. ``always`` stores the grant together with the answer; ``allow_once``
runs this one call; ``deny`` runs nothing. The card lives on the pending row's
payload (``options``, ``device_id``, ``cap``) next to the tool ``name`` and ``args``.
"""

from __future__ import annotations

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from sevn.contracts.errors import JsonObject, JsonValue
from sevn.devices import grants
from sevn.domain.errors import DomainError
from sevn.domain.pending import WithAnswer
from sevn.domain.session import open_session
from sevn.store.models import Agent, PendingRequest

type CardOption = Literal["allow_once", "always", "deny"]

OPTIONS: tuple[tuple[CardOption, str], ...] = (
    ("allow_once", "Allow once"),
    ("always", "Always allow for this bot"),
    ("deny", "Deny"),
)


def card(*, bot_name: str, device_name: str, device_id: str, cap: str, risk: str) -> JsonObject:
    """``ApprovalRequired.metadata`` for a call that has no live grant."""
    short = cap.removeprefix("device.")
    options: list[JsonValue] = [{"id": option, "label": label} for option, label in OPTIONS]
    return {
        "text": f"Let {bot_name} use {device_name}'s {short}?",
        "options": options,
        "device_id": device_id,
        "cap": cap,
        "risk": risk,
    }


def is_card(payload: dict[str, object]) -> bool:
    """True for a pending approval that carries this card's options."""
    return isinstance(payload.get("options"), list) and isinstance(payload.get("cap"), str)


async def answer(
    pending_id: str, option_id: str, *, by_device_id: str | None
) -> tuple[Literal["approve", "deny"], WithAnswer | None]:
    """Map a card option to the approval decision and what to store along with it.

    For ``always`` that is the grant: another answer that comes first then leaves no grant
    behind. It goes to the bot that owns the waiting turn, for the device and
    capability the card names. A plain approval (no card) takes no ``option_id``.
    """
    if option_id not in {option for option, _label in OPTIONS}:
        raise DomainError("invalid_params", f"unknown option: {option_id}")
    async with open_session() as session:
        row = await session.get(PendingRequest, pending_id)
        if row is None:
            raise DomainError("not_found", "pending request not found")
        if row.status != "waiting":
            raise DomainError("pending_resolved", "pending request is resolved")
        payload = row.payload
        if row.kind != "approval" or not is_card(payload):
            raise DomainError("invalid_params", "an approval takes approve or deny")
        agent = await session.get(Agent, row.agent_id)
        if agent is None:
            raise DomainError("not_found", "pending request not found")
        bot_id = agent.bot_id
    if option_id == "deny":
        return "deny", None
    if option_id == "always":
        device_id = payload.get("device_id")
        cap = payload.get("cap")
        if not isinstance(device_id, str) or not isinstance(cap, str):
            raise DomainError("invalid_params", "the card names no device capability")

        async def grant(session: AsyncSession) -> None:
            await grants.stage_grant(session, device_id, bot_id, cap, by_device_id=by_device_id)

        return "approve", grant
    return "approve", None
