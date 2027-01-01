"""A task cancelled inside a database statement always ends, also when cancelled twice.

The hang this guards against stopped the host from exiting: SQLAlchemy and aiosqlite both
stop the connection of a task that is cancelled again while its connection closes, and the
second stop was never answered.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sevn.store.db import async_engine
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_WAIT_S = 5.0


@dataclass
class Statement:
    """A statement that keeps the connection's thread busy until ``release``."""

    url: str
    started: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def _block(self) -> int:
        self.started.set()
        self.release.wait(30)
        return 1

    async def run(self) -> None:
        engine = async_engine(self.url)
        try:
            async with AsyncSession(engine) as session:
                raw = await (await session.connection()).get_raw_connection()
                assert raw.driver_connection is not None
                await raw.driver_connection.create_function("block", 0, self._block)
                await session.execute(text("SELECT block()"))
        finally:
            await engine.dispose()

    async def cancel_twice(self) -> asyncio.Task[None]:
        """Cancel the task in the statement, and again while its connection closes."""
        task = asyncio.create_task(self.run())
        assert await asyncio.to_thread(self.started.wait, _WAIT_S)
        task.cancel()
        await _settle()
        assert not task.done(), "the task waits for its connection to close"
        task.cancel()
        await _settle()
        return task


async def _settle() -> None:
    """Let every task run until it waits for the busy connection."""
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def statement(tmp_path: Path) -> Statement:
    return Statement(f"sqlite+aiosqlite:///{tmp_path / 'sevn.db'}")


async def test_a_task_cancelled_twice_in_a_statement_ends(statement: Statement) -> None:
    task = await statement.cancel_twice()
    statement.release.set()
    await asyncio.wait({task}, timeout=_WAIT_S)
    assert task.cancelled()
    helpers = asyncio.all_tasks() - {asyncio.current_task()}
    if helpers:
        await asyncio.wait(helpers, timeout=_WAIT_S)
    assert [helper for helper in helpers if not helper.done()] == []


def test_the_event_loop_closes_after_a_double_cancel(statement: Statement) -> None:
    """How the host ends: the runner cancels every task still pending and waits for it."""

    async def main() -> None:
        await statement.cancel_twice()
        # Only after the runner has cancelled the helpers that close the connection.
        threading.Timer(0.3, statement.release.set).start()

    runner = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
    runner.start()
    runner.join(2 * _WAIT_S)
    assert not runner.is_alive(), "the event loop never closed"
