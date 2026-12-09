"""Run a restricted native sub-agent with the parent turn's usage."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Literal, cast

from pydantic_ai import Agent, RunContext, Tool, UsageLimits
from pydantic_ai.models import Model

from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.log import redact_string
from sevn.secrets.redact_tools import RedactToolResults
from sevn.tools.registry import TurnDeps, register_toolset, tool_functions, toolsets_for

type Kind = Literal["general", "research", "code"]

delegate_depth: ContextVar[int] = ContextVar("delegate_depth", default=0)


async def delegate(
    ctx: RunContext[None], task: str, *, kind: Kind = "general", deps: TurnDeps | None = None
) -> str:
    if delegate_depth.get() != 0:
        raise DomainError("delegate_depth", "sub-agent depth exceeds one level")
    if deps is None:
        candidate: object = getattr(ctx, "deps", None)
        if not isinstance(candidate, TurnDeps):
            raise DomainError("invalid_params", "sub-agent caller is unavailable")
        deps = candidate
    bot = await BotService().get(deps.bot_id)
    tools: list[Tool[None]] = [
        Tool(fn, name=name, takes_ctx=False)
        for group in toolsets_for(bot)
        if group.name in {"files", "history", "memory"}
        for name, fn in tool_functions(group.factory(deps))
        if name != "files.attach"
    ]
    model = ctx.model
    if not isinstance(model, Model):
        raise DomainError("invalid_params", "sub-agents require a request-response model")
    nested: Agent[None, str] = Agent(
        model=cast("Model[object]", model),
        deps_type=None,
        tools=tools,
        capabilities=[RedactToolResults()],
        instructions=f"You are a {kind} sub-agent. Complete only the delegated task.",
    )
    token = delegate_depth.set(1)
    try:
        job = redact_string(task)
        result = await nested.run(job, usage=ctx.usage, usage_limits=UsageLimits(request_limit=20))
        output = redact_string(result.output)
        await _report(deps, kind, job, output)
        return output
    finally:
        delegate_depth.reset(token)


async def _report(deps: TurnDeps, kind: str, task: str, result: str) -> None:
    from sevn.runtime.worker import current

    worker = current()
    if worker is not None and deps.turn_id:
        await worker.hub.emit(
            "turn.step",
            deps.turn_id,
            {
                "turn_id": deps.turn_id,
                "agent_id": deps.agent_id,
                "kind": "subagent",
                "subagent_kind": kind,
                "task": task,
                "result": result,
            },
        )


def _tools(deps: TurnDeps) -> dict[str, object]:
    async def run(ctx: RunContext[None], task: str, kind: Kind = "general") -> str:
        """Delegate a focused task to one sub-agent with a bounded request budget."""
        return await delegate(ctx, task, kind=kind, deps=deps)

    return {"delegate": run}


register_toolset("delegate", _tools, {"delegate"}, contextual={"delegate"})
