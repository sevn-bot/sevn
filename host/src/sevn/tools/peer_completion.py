"""Finish the current native turn after its successful peer tool batch."""

from __future__ import annotations

from pydantic_ai import RunContext
from pydantic_ai.agent import ModelRequestNode
from pydantic_ai.capabilities import AbstractCapability, AgentNode, NodeResult, WrapNodeRunHandler
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.result import FinalResult
from pydantic_graph import End


class FinishAfterPeerMessage(AbstractCapability[None]):
    async def wrap_node_run(
        self,
        ctx: RunContext[None],
        *,
        node: AgentNode[None],
        handler: WrapNodeRunHandler[None],
    ) -> NodeResult[None]:
        if isinstance(node, ModelRequestNode) and any(
            isinstance(part, ToolReturnPart)
            and part.tool_name == "bot.message"
            and isinstance(content := part.content, dict)
            and "job_id" in content
            for part in node.request.parts
        ):
            ctx.messages.append(node.request)
            return End(FinalResult("Peer message queued."))
        return await handler(node)
