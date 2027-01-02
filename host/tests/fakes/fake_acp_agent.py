"""An SDK-backed ACP fixture. The transcript omits authorization header values."""

import asyncio
import json
import os
import sys
from pathlib import Path

from acp import run_agent, update_agent_message_text, update_agent_thought_text
from acp.schema import (
    AgentCapabilities,
    InitializeResponse,
    LoadSessionResponse,
    McpCapabilities,
    NewSessionResponse,
    PermissionOption,
    PromptResponse,
    ToolCallUpdate,
)


class FixtureAgent:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.cancelled = asyncio.Event()
        self.session = "fixture-acp-session"

    def note(self, method: str, **params: object) -> None:
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"pid": os.getpid(), "method": method, **params}) + "\n")

    def on_connect(self, conn: object) -> None:
        self.client = conn

    async def initialize(self, protocol_version: int, **_params: object) -> InitializeResponse:
        self.note("initialize")
        return InitializeResponse(
            protocol_version=protocol_version,
            agent_capabilities=AgentCapabilities(
                load_session=True, mcp_capabilities=McpCapabilities(http=True)
            ),
        )

    async def new_session(self, cwd: str, mcp_servers: list | None = None, **_params: object):
        configs = []
        for server in mcp_servers or ():
            headers = getattr(server, "headers", ())
            configs.append(
                {
                    "name": server.name,
                    "url": getattr(server, "url", ""),
                    "has_bearer": any(
                        h.name.lower() == "authorization" and h.value.startswith("Bearer ")
                        for h in headers
                    ),
                }
            )
        self.note("session/new", cwd=cwd, mcp_servers=configs)
        return NewSessionResponse(session_id=self.session)

    async def load_session(self, cwd: str, session_id: str, **_params: object):
        self.note("session/load", session_id=session_id, cwd=cwd)
        assert session_id == self.session
        return LoadSessionResponse()

    async def prompt(self, session_id: str, prompt: list, **_params: object) -> PromptResponse:
        text = " ".join(getattr(block, "text", "") for block in prompt)
        self.note("session/prompt", session_id=session_id, text=text)
        if "approval" in text:
            outcome = await self.client.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="fixture-change", title="Change fixture"),
                options=[
                    PermissionOption(option_id="ok", name="Allow", kind="allow_once"),
                    PermissionOption(option_id="no", name="Reject", kind="reject_once"),
                ],
            )
            self.note("permission-result", outcome=outcome.model_dump(mode="json"))
        # A test picks the reply by writing it between << and >>.
        _, marked, said = text.partition("<<")
        reply = said.partition(">>")[0] if marked else "fixture ACP reply"
        if marked:
            await self.client.session_update(session_id, update_agent_thought_text(reply))
        await self.client.session_update(session_id, update_agent_message_text(reply))
        if "hold" in text and "steer" not in text:
            await self.cancelled.wait()
            self.cancelled.clear()
            return PromptResponse(stop_reason="cancelled")
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, session_id: str, **_params: object) -> None:
        self.note("session/cancel", session_id=session_id)
        self.cancelled.set()


if __name__ == "__main__":
    asyncio.run(run_agent(FixtureAgent(Path(sys.argv[1]))))
