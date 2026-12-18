"""One host, one owner, one paired phone and one bot, for device turns (plan 0085).

Used by the review-finding tests; product imports stay inside functions.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from support.chat import arm_home, poll_rows
from support.devices import connect_device, wait_caps
from support.memory import MemoryHost, memory_host
from support.pairing import Device, call, op_id, owner_client, pair_device, register_methods


@dataclass
class World:
    host: MemoryHost
    owner: Any
    phone: Device
    bot_id: str
    home: Path


@asynccontextmanager
async def device_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, policy: str = "ask"
) -> AsyncIterator[World]:
    from sevn.runtime.models import use_model

    arm_home(monkeypatch, tmp_path)
    async with memory_host(tmp_path, monkeypatch) as host:
        register_methods()
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        bot = await ok_call(owner, "bots.create", name="Nimbus", approval_policy=policy)
        try:
            yield World(host=host, owner=owner, phone=phone, bot_id=bot["id"], home=tmp_path)
        finally:
            use_model(None)


async def ok_call(client: Any, method: str, **params: Any) -> dict[str, Any]:
    """A mutating request that must succeed; returns its result."""
    res = await call(client, method, {**params, "op_id": op_id()})
    assert "r" in res, res
    return res["r"]


async def online(world: World, caps: list[str]) -> Any:
    """A live phone session advertising ``caps``."""
    client = await connect_device(world.host, world.phone, caps=caps)
    await wait_caps(world.home, world.phone.id, set(caps))
    return client


async def wait_offline(world: World, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while world.host.hub.device_peers(world.phone.id):
        assert asyncio.get_running_loop().time() < deadline, "the phone session never closed"
        await asyncio.sleep(0.01)


async def grant(world: World, cap: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
    return await ok_call(
        world.owner,
        "device_grants.grant",
        device_id=world.phone.id,
        bot_id=world.bot_id,
        cap=cap,
        options=options or {},
    )


async def start_turn(
    world: World, name: str, args: dict[str, Any], *, offered: list[list[str]] | None = None
) -> None:
    """Send a message whose scripted turn finds the device tool ``name`` and calls it.

    ``offered`` receives the tool names of each model request.
    """
    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    use_model(
        function_model(
            [
                [{"kind": "tool", "name": "search_tools", "args": {"queries": [name]}}],
                [{"kind": "tool", "name": name, "args": args}],
                [{"kind": "text", "text": "Done."}],
            ],
            offered=offered,
        )
    )
    bind(world.host.hub)
    await ok_call(world.owner, "messages.send", bot_id=world.bot_id, text="use the phone")


async def waiting_pending(world: World) -> dict[str, Any]:
    """The one request ``pending.list`` shows, once the turn waits on it."""
    await poll_rows(
        world.home, "SELECT id FROM pending_requests WHERE status = 'waiting'", (), bool
    )
    listed = await call(world.owner, "pending.list", {})
    assert "r" in listed, listed
    assert len(listed["r"]["pending"]) == 1, listed
    return listed["r"]["pending"][0]


async def finished_turn(world: World, status: str = "done") -> dict[str, Any]:
    """The only turn, once it reaches ``status``; ``model_messages`` is decoded."""
    rows = await poll_rows(
        world.home,
        "SELECT id, status, model_messages FROM turns",
        (),
        lambda found: bool(found) and found[-1]["status"] == status,
    )
    turn = dict(rows[-1])
    raw = turn["model_messages"]
    turn["model_messages"] = json.loads(raw) if isinstance(raw, str) else raw
    return turn
