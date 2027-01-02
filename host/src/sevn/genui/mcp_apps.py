"""Persist bounded MCP App HTML and associate it with the originating bot."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal, cast
from urllib.parse import urlsplit

from sqlalchemy import select

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import AppsReadParams, AppsReadResult
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.actions import can_view_bot
from sevn.genui.validate import contains_credentials
from sevn.protocol.hub import Hub
from sevn.protocol.registry import Ctx, method
from sevn.runtime.turn_store import message_event
from sevn.store.db import utcnow
from sevn.store.models import Agent, Event, McpAppAttachment, Message, Thread, Turn, UiSurface

RESOURCE_TIMEOUT_S = 10.0
RESOURCE_LIMIT = 2 * 1024 * 1024
MCP_APP_MIME = "text/html;profile=mcp-app"
APP_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self'"
    ),
}

# The opaque bootstrap sends a port to its own origin. Opening its document
# leaves the response's CSP and iframe sandbox in force for the app markup.
APP_FRAME = """<!doctype html><meta charset="utf-8"><script>
  (() => {
    const binding = location.hash.slice(1);
    if (parent !== window && /^[0-9a-f]{32}$/.test(binding)) {
      const channel = new MessageChannel();
      channel.port1.onmessage = ({ data }) => {
        channel.port1.close();
        if (typeof data !== "string") return;
        document.open();
        document.write(data);
        document.close();
      };
      parent.postMessage({ type: "sevn:app-frame", binding }, location.origin, [channel.port2]);
    }
  })();
</script>"""

type AppErrorCode = Literal["app_invalid", "app_timeout", "app_too_large", "app_not_found"]


class McpAppError(Exception):
    def __init__(self, code: AppErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def resource_uri(metadata: object) -> str | None:
    """Read the 2026-01-26 Apps extension's resource declaration."""
    if not isinstance(metadata, dict):
        return None
    ui = cast(dict[str, object], metadata).get("ui")
    if not isinstance(ui, dict):
        return None
    uri = cast(dict[str, object], ui).get("resourceUri")
    return uri if isinstance(uri, str) and _is_ui_uri(uri) else None


def _is_ui_uri(uri: str) -> bool:
    try:
        parsed = urlsplit(uri)
        return parsed.scheme == "ui" and bool(parsed.netloc) and len(uri) <= 1024
    except ValueError:
        return False


async def store_ui_resource(
    *,
    uri: str,
    agent_id: str,
    read_resource: Callable[[str], Awaitable[str]],
    turn_id: str | None = None,
    hub: Hub | None = None,
) -> McpAppAttachment:
    if not _is_ui_uri(uri) or contains_credentials(uri):
        raise McpAppError("app_invalid", "invalid MCP App resource URI")
    try:
        async with asyncio.timeout(RESOURCE_TIMEOUT_S):
            html = await read_resource(uri)
    except TimeoutError:
        raise McpAppError("app_timeout", "MCP App resource fetch exceeded its timeout") from None
    if not html:
        raise McpAppError("app_invalid", "MCP App resource must be HTML text")
    if len(html.encode()) > RESOURCE_LIMIT:
        raise McpAppError("app_too_large", "MCP App resource is larger than 2 MiB")
    if contains_credentials(html):
        raise McpAppError("app_invalid", "MCP App resource contains credential material")
    event: Event | None = None
    async with open_session() as session:
        agent = await session.get(Agent, agent_id)
        if agent is None:
            raise McpAppError("app_not_found", "MCP App agent not found")
        if agent.status == "archived":
            raise McpAppError("app_invalid", "MCP App agent is archived")
        attachment = McpAppAttachment(
            id=new_id("app_"),
            bot_id=agent.bot_id,
            agent_id=agent.id,
            resource_uri=uri,
            html=html,
            created_at=utcnow(),
        )
        session.add(attachment)
        if turn_id is not None:
            turn = await session.get(Turn, turn_id)
            if turn is None or turn.agent_id != agent_id:
                raise McpAppError("app_not_found", "MCP App turn not found")
            message = Message(
                id=new_id("msg_"),
                agent_id=agent.id,
                turn_id=turn.id,
                thread_id=turn.thread_id,
                role="assistant",
                author=agent.bot_id,
                created_at=utcnow(),
                parts=[
                    {
                        "type": "mcp_app",
                        "attachment_id": attachment.id,
                        "surface_id": attachment.id,
                    }
                ],
            )
            session.add(message)
            await session.flush()
            session.add(
                UiSurface(
                    id=attachment.id, agent_id=agent.id, message_id=message.id, state=[], version=1
                )
            )
            event = message_event(message)
            session.add(event)
        await session.commit()
    if hub is not None and event is not None:
        await hub.relay(event)
    return attachment


async def app_attachment(attachment_id: str) -> McpAppAttachment | None:
    async with open_session() as session:
        return await session.get(McpAppAttachment, attachment_id)


@method(
    "apps.read",
    params=AppsReadParams,
    result=AppsReadResult,
    mutating=False,
    scope="member",
    sensitive=True,
)
async def read_app(ctx: Ctx, params: AppsReadParams) -> AppsReadResult:
    if not await can_view_bot(ctx, params.bot_id):
        raise ProtocolError("forbidden", "forbidden")
    async with open_session() as session:
        row = (
            await session.execute(
                select(McpAppAttachment.html, Message.parts)
                .join(Agent, Agent.id == McpAppAttachment.agent_id)
                .join(UiSurface, UiSurface.id == McpAppAttachment.id)
                .join(Message, Message.id == UiSurface.message_id)
                .join(Thread, Thread.id == Message.thread_id)
                .where(
                    McpAppAttachment.id == params.attachment_id,
                    McpAppAttachment.bot_id == params.bot_id,
                    Agent.bot_id == params.bot_id,
                    UiSurface.agent_id == Agent.id,
                    Message.id == params.message_id,
                    Message.agent_id == Agent.id,
                    Thread.bot_id == params.bot_id,
                )
            )
        ).one_or_none()
    if row is None:
        raise ProtocolError("app_not_found", "MCP App not found")
    html, parts = row
    expected = {
        "type": "mcp_app",
        "attachment_id": params.attachment_id,
        "surface_id": params.attachment_id,
    }
    if expected not in parts:
        raise ProtocolError("app_not_found", "MCP App not found")
    if len(html.encode()) > RESOURCE_LIMIT:
        raise ProtocolError("app_too_large", "MCP App resource is larger than 2 MiB")
    if not html or contains_credentials(html):
        raise ProtocolError("app_invalid", "invalid MCP App resource")
    return AppsReadResult(html=html)
