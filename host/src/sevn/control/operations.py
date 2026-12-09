"""Synchronize managed process starts with owner profile changes."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Literal

from sevn.contracts.host_control import EffectiveProfile

type Field = Literal["packages", "services"]

lock = asyncio.Lock()
_running: set[tuple[Field, asyncio.Task[object]]] = set()


def start[T](field: Field, operation: Coroutine[None, None, T]) -> asyncio.Task[T]:
    task = asyncio.create_task(operation)
    entry = (field, task)
    _running.add(entry)
    task.add_done_callback(lambda _: _running.discard(entry))
    return task


async def stop_disallowed(selected: EffectiveProfile) -> None:
    tasks = [
        task
        for field, task in _running
        if selected.level == "restricted" or getattr(selected, field) == "never"
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
