"""Agent protocol methods (D10)."""

from __future__ import annotations

from sevn.api.errors import raise_protocol
from sevn.contracts.methods import (
    AgentsGetParams,
    AgentsListParams,
    AgentsListResult,
    AgentSwitchRuntimeParams,
)
from sevn.domain.agents import AgentRecord, AgentService
from sevn.domain.errors import DomainError
from sevn.protocol.registry import Ctx, method


@method("agents.list", params=AgentsListParams, result=AgentsListResult, mutating=False)
async def agents_list(_ctx: Ctx, params: AgentsListParams) -> AgentsListResult:
    try:
        agents = await AgentService().list(params.bot_id)
    except DomainError as exc:
        raise_protocol(exc)
    return AgentsListResult(agents=agents)


@method("agents.get", params=AgentsGetParams, result=AgentRecord, mutating=False)
async def agents_get(_ctx: Ctx, params: AgentsGetParams) -> AgentRecord:
    try:
        return await AgentService().get(params.agent_id)
    except DomainError as exc:
        raise_protocol(exc)


@method(
    "agents.switch_runtime",
    params=AgentSwitchRuntimeParams,
    result=AgentRecord,
    mutating=True,
    scope="owner",
)
async def agents_switch_runtime(ctx: Ctx, params: AgentSwitchRuntimeParams) -> AgentRecord:
    try:
        agent = await AgentService().switch_runtime(params.agent_id, params.runtime)
    except DomainError as exc:
        raise_protocol(exc)
    await ctx.hub.emit(
        "agent.updated",
        agent.id,
        {
            "agent_id": agent.id,
            "thread_id": agent.thread_id,
            "runtime": agent.runtime,
        },
    )
    return agent
