"""Create an owner-review request on the disposable browser test host."""

import asyncio
import json
import os
import sys

from sevn.domain.agents import AgentService
from sevn.domain.bots import BotService
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.models import Turn
from sevn.tools.bot_profiles import BotProposal, create_bot
from sevn.tools.registry import TurnDeps


async def seed(home: str) -> None:
    os.environ["SEVN_HOME"] = home
    bot = await BotService().create("Review fixture", approval_policy="ask")
    agent = await AgentService().spawn(bot.id)
    turn = new_id("turn_")
    async with open_session() as session:
        session.add(
            Turn(
                id=turn,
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
    await create_bot(
        TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn),
        BotProposal(name="Proposed child", title="Draft title", skills=["pdf"]),
    )
    sys.stdout.write(json.dumps({"bot": bot.id, "agent": agent.id}))


if __name__ == "__main__":
    asyncio.run(seed(sys.argv[1]))
