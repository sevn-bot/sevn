"""What a lane's next runtime is told of the conversation, and when it is told."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_jev import FakeJev
from support.chat import connected, fetch_all, load_modules, mint_id, ok, poll_rows, request


@dataclass
class _Runtime:
    """Answers each request with a numbered reply, and can be held or stopped by its quota."""

    name: str
    texts: list[str] = field(default_factory=list)
    steers: list[str] = field(default_factory=list)
    quota_stops: int = 0
    hold: asyncio.Event | None = None
    running: asyncio.Event = field(default_factory=asyncio.Event)

    async def open(self, agent: Any) -> Any:
        from sevn.runtime.base import SessionRef

        return SessionRef(agent_id=agent.id)

    def enqueue(self, _agent_id: str, text: str) -> bool:
        self.steers.append(text)
        return True

    async def run_turn(self, turn: Any) -> AsyncIterator[Any]:
        from sevn.runtime.events import RuntimeEvent

        self.texts.append(turn.text)
        reply = f"{self.name}-reply-{len(self.texts)}"
        self.running.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.quota_stops:
            self.quota_stops -= 1
            yield RuntimeEvent(kind="turn_finished", stop="quota", reason="fixture quota")
            return
        yield RuntimeEvent(kind="text_delta", text=reply)
        yield RuntimeEvent(kind="turn_finished", stop="completed", reason=reply)

    async def close(self, _agent_id: str) -> None:
        pass


@dataclass
class _Lane:
    home: Path
    host: Any
    client: Any
    bot_id: str
    main: _Runtime
    other: _Runtime
    agent_id: str | None = None

    async def post(self, text: str) -> str:
        """Send ``text`` to the lane and return its job."""
        params = {"bot_id": self.bot_id, "text": text, "op_id": mint_id("op_")}
        if self.agent_id is not None:
            params["agent_id"] = self.agent_id
        job = ok((await request(self.client, "messages.send", params))[0])
        self.agent_id = str(job["agent_id"])
        return str(job["job_id"])

    async def done(self, job_id: str) -> None:
        await poll_rows(
            self.home,
            "SELECT status FROM jobs WHERE id = ?",
            (job_id,),
            lambda rows: bool(rows) and rows[0]["status"] == "done",
        )

    async def steer(self, text: str) -> None:
        """Send ``text`` into the running turn, which must take it."""
        from sevn.decisions.jev import use_client

        use_client(
            FakeJev(
                script=[
                    {
                        "message.intent": ("steer", 0.95),
                        "message.target_agent": (self.agent_id, 0.94),
                        "delivery.mode": ("steer", 0.92),
                    }
                ]
            )
        )
        try:
            await self.done(await self.post(text))
        finally:
            use_client(None)
        assert self.main.steers[-1] == text

    async def switch(self) -> None:
        params = {"agent_id": self.agent_id, "runtime": "claude", "op_id": mint_id("op_")}
        ok((await request(self.client, "agents.switch_runtime", params))[0])


@asynccontextmanager
async def _lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, backup: bool = False
) -> AsyncIterator[_Lane]:
    from sevn.runtime import worker

    load_modules("sevn.api.agents", "sevn.api.bots", "sevn.api.messages")
    main, other = _Runtime("main"), _Runtime("other")
    monkeypatch.setattr(worker, "PydanticAIRuntime", lambda: main)
    monkeypatch.setattr(worker, "ClaudeRuntime", lambda **_kwargs: other)
    async with connected(tmp_path, monkeypatch) as (host, client):
        worker.bind(host.hub)
        params: dict[str, Any] = {"name": "Nimbus", "op_id": mint_id("op_")}
        bot = ok((await request(client, "bots.create", params))[0])
        if backup:
            params = {
                "bot_id": bot["id"],
                "backup_runtime": "claude",
                "backup_model": "claude:sonnet",
                "op_id": mint_id("op_"),
            }
            ok((await request(client, "bots.update", params))[0])
        yield _Lane(tmp_path, host, client, str(bot["id"]), main, other)


def _split(text: str) -> tuple[str, str]:
    """The handoff packet and what follows it."""
    assert text.startswith("Runtime handoff\n")
    packet, request_heading, rest = text.partition("\n\nCurrent request\n")
    assert request_heading
    return packet, rest


def _in_order(text: str, *parts: str) -> None:
    assert [text.count(part) for part in parts] == [1] * len(parts)
    places = [text.index(part) for part in parts]
    assert places == sorted(places)


async def test_a_switch_hands_over_only_turns_that_are_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message is stored when it is queued, so the thread already holds later requests."""
    from sevn.runtime import worker

    async with _lane(tmp_path, monkeypatch) as lane:
        await lane.done(await lane.post("opening-marker"))
        stopped = worker.current()
        assert stopped is not None
        await stopped.aclose()
        jobs = [await lane.post(f"{name}-marker") for name in ("second", "third", "fourth")]
        await lane.switch()
        assert lane.agent_id is not None
        worker.bind(lane.host.hub).kick(lane.agent_id)
        await lane.done(jobs[-1])

        packet, rest = _split(lane.other.texts[0])
        _in_order(packet, "user: opening-marker", "assistant: main-reply-1")
        assert "second-marker" not in packet
        assert rest == "second-marker"
        assert "third-marker" not in packet and "fourth-marker" not in packet
        # The runtime now holds the lane itself: no second packet.
        assert lane.other.texts[1:] == ["third-marker", "fourth-marker"]


async def test_handed_over_turns_are_in_the_order_they_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message that waited is older than the reply it waited for."""
    async with _lane(tmp_path, monkeypatch, backup=True) as lane:
        lane.main.quota_stops = 1
        lane.main.hold = asyncio.Event()
        await lane.post("opening-marker")
        await asyncio.wait_for(lane.main.running.wait(), 10)
        await lane.post("second-marker")
        last = await lane.post("third-marker")
        lane.main.hold.set()
        await lane.done(last)

        first, second, third = (_split(text) for text in lane.other.texts)
        assert "-marker" not in first[0] and first[1] == "opening-marker"
        _in_order(second[0], "user: opening-marker", "assistant: other-reply-1")
        assert "second-marker" not in second[0] and "third-marker" not in second[0]
        _in_order(
            third[0],
            "user: opening-marker",
            "assistant: other-reply-1",
            "user: second-marker",
            "assistant: other-reply-2",
        )
        assert "third-marker" not in third[0] and third[1] == "third-marker"


async def test_a_switch_after_a_steered_turn_hands_the_steering_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _lane(tmp_path, monkeypatch) as lane:
        lane.main.hold = asyncio.Event()
        opening = await lane.post("opening-marker")
        await asyncio.wait_for(lane.main.running.wait(), 10)
        await lane.steer("steer-marker")
        lane.main.hold.set()
        await lane.done(opening)
        await lane.switch()
        await lane.done(await lane.post("next-marker"))

        packet, rest = _split(lane.other.texts[0])
        _in_order(packet, "user: opening-marker", "user: steer-marker", "assistant: main-reply-1")
        assert rest == "next-marker"


async def test_the_main_runtime_gets_the_handoff_back_after_a_steered_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The steering message has the newest finished turn, and no runtime ran that one."""
    monkeypatch.setenv("SEVN_RUNTIME__FAILOVER_COOLDOWN", "0s")
    async with _lane(tmp_path, monkeypatch, backup=True) as lane:
        lane.main.quota_stops = 1
        lane.main.hold = asyncio.Event()
        opening = await lane.post("opening-marker")
        await asyncio.wait_for(lane.main.running.wait(), 10)
        await lane.steer("steer-marker")
        lane.main.hold.set()
        await lane.done(opening)
        turns = fetch_all(tmp_path, "SELECT runtime FROM turns ORDER BY started_at")
        assert [row["runtime"] for row in turns] == ["claude", None]
        await lane.done(await lane.post("next-marker"))

        packet, rest = _split(lane.main.texts[1])
        _in_order(packet, "user: opening-marker", "user: steer-marker", "assistant: other-reply-1")
        assert rest == "next-marker"


async def test_a_failover_keeps_what_steered_the_stopped_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stopped runtime took the message, so nothing else would tell the backup."""
    async with _lane(tmp_path, monkeypatch, backup=True) as lane:
        lane.main.quota_stops = 1
        lane.main.hold = asyncio.Event()
        opening = await lane.post("opening-marker")
        await asyncio.wait_for(lane.main.running.wait(), 10)
        await lane.post("waiting-marker")
        await lane.steer("steer-marker")
        lane.main.hold.set()
        await lane.done(opening)

        packet, rest = _split(lane.other.texts[0])
        assert "-marker" not in packet
        _in_order(rest, "opening-marker", "steer-marker")
        assert "waiting-marker" not in rest
