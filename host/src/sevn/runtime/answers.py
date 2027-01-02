"""Answer one tool approval and resume its turn (D8).

The ``pending.answer`` protocol method and the offline eval runner (plan 0095
convention 12) both go through ``answer_approval``, so an eval's approval takes the
same path as the owner's.
"""

from __future__ import annotations

from typing import Literal

from sevn.domain.errors import DomainError
from sevn.domain.pending import PendingRecord, PendingService, WithAnswer
from sevn.protocol.hub import Hub
from sevn.runtime.base import ToolDecision
from sevn.runtime.live_approvals import release_live_approval
from sevn.runtime.runtimes.claude import release_permission
from sevn.runtime.worker import current

type ApprovalAnswer = Literal["approve", "deny"]


async def answer_approval(
    hub: Hub, pending_id: str, decision: ApprovalAnswer, *, also: WithAnswer | None = None
) -> PendingRecord:
    """Record ``decision`` and wake the runtime waiting on it, or resume the turn.

    ``also`` writes in the same transaction as the decision.

    ``not_found`` when no live wait, no other open request and no worker can carry
    the answer forward.
    """
    record = await PendingService().resolve(pending_id, decision, also=also)
    live = release_live_approval(record.id, decision) or await release_permission(
        record.id, decision
    )
    waiting = False if live else await PendingService().has_waiting(record.turn_id)
    worker = current()
    if not live and not waiting and worker is None:
        raise DomainError("not_found", "pending request not found")
    await hub.emit(
        "pending.resolved",
        record.id,
        {
            "pending_id": record.id,
            "turn_id": record.turn_id,
            "agent_id": record.agent_id,
            "status": "resolved",
        },
    )
    if live or waiting or worker is None:
        return record
    pairs = await PendingService().decisions(record.turn_id)
    decisions = tuple(ToolDecision(tool_call_id=call_id, approved=ok) for call_id, ok in pairs)
    worker.start_resume(record.agent_id, record.turn_id, decisions)
    return record


__all__ = ["ApprovalAnswer", "answer_approval"]
