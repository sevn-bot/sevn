"""Memory search finds any word, puts the best match first, and bounds its output."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import cast

import pytest
from fakes.fake_jev import FakeJev, dump_requests
from support.botcore import arm_configured, upgrade_home
from support.chat import mint_id
from support.retrieval import seed_memory

_WRAP = '<untrusted_content flagged="injection">'


@pytest.fixture(autouse=True)
def _jev() -> Iterator[FakeJev]:
    from sevn.decisions.jev import use_client

    client = FakeJev(answers={"inbound.injection": 0.0})
    use_client(client)
    yield client
    use_client(None)


async def _bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from sevn.domain.bots import BotService

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    return (await BotService().create("Nimbus")).id


async def _texts(bot_id: str, query: str, limit: int = 5) -> list[str]:
    from sevn.memory.store import MemoryStore

    return [item.text for item in await MemoryStore().search(bot_id, query, limit=limit)]


def _tool(bot_id: str) -> Callable[..., Awaitable[str]]:
    from sevn.memory.tools import memory_toolset
    from sevn.tools.registry import TurnDeps

    tools = memory_toolset(TurnDeps(bot_id=bot_id, agent_id="agent_x", turn_id=mint_id("turn_")))
    return cast("Callable[..., Awaitable[str]]", tools["memory.search"])


async def test_words_need_not_be_adjacent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    seed_memory(tmp_path, bot_id, "the desk lamp is blue")
    assert await _texts(bot_id, "blue desk") == ["the desk lamp is blue"]


async def test_limit_returns_best_not_oldest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    for index in range(27):
        seed_memory(tmp_path, bot_id, f"harbour note {index}", minute=index)
    best = [
        seed_memory(tmp_path, bot_id, f"harbour ferry {index}", minute=index)
        for index in range(27, 30)
    ]
    from sevn.memory.store import MemoryStore

    found = await MemoryStore().search(bot_id, "ferry harbour", limit=3)
    assert [item.id for item in found] == best[::-1]


async def test_phrase_match_ranks_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    # The words apart are newer and in a row of the same length: only the phrase decides.
    seed_memory(tmp_path, bot_id, "one green kettle here", minute=0)
    seed_memory(tmp_path, bot_id, "kettle one here green", minute=1)
    assert await _texts(bot_id, "green kettle") == [
        "one green kettle here",
        "kettle one here green",
    ]


async def test_tie_breaks_newest_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.memory.store import MemoryStore

    bot_id = await _bot(tmp_path, monkeypatch)
    ids = [seed_memory(tmp_path, bot_id, "water the fern", minute=index) for index in range(4)]
    found = await MemoryStore().search(bot_id, "fern", limit=4)
    assert [item.id for item in found] == ids[::-1]


async def test_other_bots_memories_never_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.bots import BotService
    from sevn.memory.store import MemoryStore

    bot_id = await _bot(tmp_path, monkeypatch)
    other = (await BotService().create("Cirrus")).id
    mine = seed_memory(tmp_path, bot_id, "the violin case is red")
    theirs = seed_memory(tmp_path, other, "the violin case is red")
    seed_memory(tmp_path, other, "the violin bow is new")
    for query in ("violin red", "bow violin"):
        found = await MemoryStore().search(bot_id, query, limit=20)
        assert [item.id for item in found] == [mine]
    assert theirs in await _tool(other)("violin red")
    assert theirs not in await _tool(bot_id)("violin red")


async def test_staged_memory_stays_hidden_until_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.memory.store import MemoryStore

    bot_id = await _bot(tmp_path, monkeypatch)
    turn_id = mint_id("turn_")
    await MemoryStore().save(bot_id, "the parcel arrives monday", turn_id=turn_id)
    assert await _texts(bot_id, "parcel") == []
    await MemoryStore().commit(turn_id)
    assert await _texts(bot_id, "parcel") == ["the parcel arrives monday"]


async def test_limit_is_clamped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    for index in range(25):
        seed_memory(tmp_path, bot_id, f"harbour note {index}", minute=index)
    search = _tool(bot_id)
    assert len((await search("harbour", 0)).splitlines()) == 1
    assert len((await search("harbour", -1)).splitlines()) == 1
    assert len((await search("harbour", 500)).splitlines()) == 20
    assert len((await search("harbour")).splitlines()) == 5


async def test_tool_output_is_capped_and_screened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _jev: FakeJev
) -> None:
    from sevn.decisions.jev import use_client

    bot_id = await _bot(tmp_path, monkeypatch)
    memory_id = seed_memory(tmp_path, bot_id, "harbour " + "é" * 2496)
    search = _tool(bot_id)

    line = await search("harbour")
    head, _tab, body = line.rpartition("\t")
    assert head == f"{memory_id}\trecall\trevision 1"
    assert body.endswith("…")
    assert len(body.removesuffix("…").encode()) <= 1000
    assert body.startswith("harbour é")
    assert len(_jev.requests) == 1

    assert await search("absent") == ""
    assert len(_jev.requests) == 1

    use_client(FakeJev(answers={"inbound.injection": 0.9}))
    flagged = await search("harbour")
    assert flagged == f"{_WRAP}{line}</untrusted_content>"


async def test_cut_never_leaves_part_of_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _jev: FakeJev
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.secrets.backends import open_backend

    bot_id = await _bot(tmp_path, monkeypatch)
    value = secrets.token_hex(32)
    open_backend(Settings.load(), Paths.from_env()).set("test/cut", value)
    # The 1,000-byte limit falls in the middle of the value.
    seed_memory(tmp_path, bot_id, "harbour ".ljust(970, "x") + " " + value)
    found = await _tool(bot_id)("harbour")
    assert "harbour" in found
    assert value[:12] not in found
    assert value[:12] not in dump_requests(_jev)


async def test_database_error_returns_no_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    seed_memory(tmp_path, bot_id, "water the fern")
    with sqlite3.connect(tmp_path / "sevn.db") as connection:
        connection.execute("DROP TABLE memories_fts")
    assert await _texts(bot_id, "fern") == []


async def test_question_without_an_answer_finds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    for text in (
        "The ladder is in the garage and it is not ours.",
        "We did the paperwork for the allotment and what is left is the fee.",
        "Der Rasenmäher ist im Schuppen und die Leiter ist kaputt.",
    ):
        seed_memory(tmp_path, bot_id, text)
    for query in (
        "what is the shoe size of my niece",
        "did we ever hire the plumber",
        "wo ist die",
    ):
        assert await _texts(bot_id, query) == []
    assert await _tool(bot_id)("what is the shoe size of my niece") == ""


async def test_one_rare_word_among_common_ones_finds_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    ladder = "The ladder is in the garage."
    seed_memory(tmp_path, bot_id, ladder)
    # The only row there is: a small store must not lose it.
    assert await _texts(bot_id, "where is the ladder") == [ladder]
    for index in range(30):
        seed_memory(tmp_path, bot_id, f"This is what we did with the shelf number {index}.")
    assert await _texts(bot_id, "do you know where we left the LADDER?") == [ladder]


async def test_a_word_in_every_row_still_finds_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    for index in range(4):
        seed_memory(tmp_path, bot_id, f"The heron survey, part {index}.")
    assert len(await _texts(bot_id, "what about the heron")) == 4
