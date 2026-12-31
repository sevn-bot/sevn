"""Measured model context and redacted actions retained for the lane inspector."""

import re
from collections.abc import Mapping
from typing import cast

from sqlalchemy import select

from sevn.contracts.panel import (
    ContextUsage,
    HistoryParams,
    HistoryResult,
    RecallUsage,
    ToolAction,
)
from sevn.domain.session import open_session
from sevn.log import redact_string
from sevn.memory.recall import RecallReport
from sevn.protocol.hub import Hub
from sevn.runtime.events import RuntimeEvent
from sevn.store.models import Event


async def was_compacted(agent_id: str) -> bool:
    """Whether a turn of this lane had its older messages summarized."""
    return bool(await _compactions(agent_id))


async def context_sample(
    hub: Hub,
    bot_id: str,
    agent_id: str,
    turn_id: str,
    used: int | None,
    window: int | None,
    compacted: bool,
) -> None:
    markers = await _compactions(agent_id)
    if compacted and turn_id not in markers:
        markers = [*markers[-99:], turn_id]
    sample = ContextUsage(
        agent_id=agent_id,
        turn_id=turn_id,
        used_tokens=used,
        window_tokens=window,
        compactions=markers,
    )
    await hub.emit("turn.context", agent_id, {"bot_id": bot_id, **sample.model_dump()})


async def _compactions(agent_id: str) -> list[str]:
    """The lane's compacted turns, from its newest context event."""
    async with open_session() as session:
        latest = await session.scalar(
            select(Event)
            .where(Event.type == "turn.context", Event.entity == agent_id)
            .order_by(Event.seq.desc())
            .limit(1)
        )
    return ContextUsage.model_validate(latest.payload).compactions if latest else []


async def recall_sample(
    hub: Hub, bot_id: str, agent_id: str, turn_id: str, report: RecallReport
) -> None:
    """Record which stored rows a prompt gained. Ids and sizes only: never the text or the query."""
    usage = RecallUsage(
        bot_id=bot_id,
        agent_id=agent_id,
        turn_id=turn_id,
        source=report.source,
        mode=report.mode,
        injected=list(report.injected),
        skipped=list(report.skipped),
        candidates=report.candidates,
        budget_bytes=report.budget_bytes,
        used_bytes=report.used_bytes,
    )
    await hub.emit("turn.recall", agent_id, usage.model_dump())


async def record_action(
    hub: Hub,
    bot_id: str,
    agent_id: str,
    turn_id: str,
    event: RuntimeEvent,
    started: RuntimeEvent | None,
) -> None:
    tool = event.name or "tool"
    args = (started.args if started else None) or {}
    name: object = tool
    if tool in {"shell", "Bash"}:
        kind = "command"
        name = args.get("command", tool)
    elif tool in {"file.read", "read_file", "Read"}:
        kind = "file.read"
        name = args.get("path", args.get("file_path", tool))
    elif tool in {"file.write", "file.edit", "write_file", "edit_file", "Edit", "Write"}:
        kind = "file.saved"
        name = args.get("path", args.get("file_path", tool))
    else:
        kind = "tool"
    exit_code = event.exit_code
    if kind == "command" and exit_code is None and event.text:
        header = re.match(r"^exit code: (-?[0-9]+)(?:\n|$)", event.text)
        if header is not None:
            exit_code = int(header[1])
    action = ToolAction(
        seq=0,
        turn_id=turn_id,
        agent_id=agent_id,
        kind=kind,
        name=redact_string(name if isinstance(name, str) else tool)[:512],
        output=redact_string(event.text or "")[:8192],
        exit_code=exit_code,
    )
    # ``tool`` keeps the name the runtime called the tool by: ``name`` may be its path or command.
    await hub.emit(
        "turn.step",
        turn_id,
        {"bot_id": bot_id, "tool": tool, **action.model_dump(exclude={"seq"})},
    )


async def history(params: HistoryParams) -> HistoryResult:
    scope = Event.payload["bot_id"].as_string() == params.bot_id
    if params.agent_id is not None:
        scope = scope & (Event.payload["agent_id"].as_string() == params.agent_id)
    async with open_session() as session:
        rows = await session.scalars(
            select(Event)
            .where(scope, Event.type == "turn.step")
            .order_by(Event.seq.desc())
            .limit(params.limit)
        )
        actions = [ToolAction.model_validate({**row.payload, "seq": row.seq}) for row in rows]
        last = await session.scalar(
            select(Event)
            .where(scope, Event.type == "turn.context")
            .order_by(Event.seq.desc())
            .limit(1)
        )
    return HistoryResult(
        actions=actions, context=ContextUsage.model_validate(last.payload) if last else None
    )


def safe_output(value: object) -> tuple[str | None, int | None]:
    if isinstance(value, str):
        return value, None
    if isinstance(value, Mapping):
        fields = cast("Mapping[object, object]", value)
        output = "\n".join(
            item for key in ("stdout", "stderr") if isinstance(item := fields.get(key), str)
        )
        code = fields.get("exit_code", fields.get("returncode"))
        return output, code if type(code) is int else None
    return None, None
