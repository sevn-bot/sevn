"""Seed a paired-host app via the same attachment service as MCP results."""

import asyncio
import os
import sys

from sevn.domain.agents import AgentService
from sevn.domain.bots import BotService
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.mcp_apps import store_ui_resource
from sevn.store.db import utcnow
from sevn.store.models import Turn


async def seed(home: str, html: str) -> None:
    os.environ["SEVN_HOME"] = home
    bot = await BotService().create("Remote app bot")
    agent = await AgentService().spawn(bot.id)
    turn_id = new_id("turn_")
    async with open_session() as session:
        session.add(
            Turn(
                id=turn_id,
                agent_id=agent.id,
                thread_id=agent.thread_id,
                job_ids=[],
                status="done",
                model="test",
                usage={},
                started_at=utcnow(),
            )
        )
        await session.commit()

    async def read_resource(_uri: str) -> str:
        return html

    await store_ui_resource(
        uri="ui://fixture/panel", agent_id=agent.id, read_resource=read_resource, turn_id=turn_id
    )


if __name__ == "__main__":
    asyncio.run(seed(sys.argv[1], sys.argv[2]))
