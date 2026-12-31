"""History search finds any word, puts the best match first, and returns snippets."""

from __future__ import annotations

import inspect
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fakes.fake_jev import FakeJev, dump_requests
from support.botcore import arm_configured, upgrade_home
from support.canary import canary
from support.chat import insert_turn, mint_id
from support.retrieval import seed_memory, seed_message


@pytest.fixture(autouse=True)
def _jev() -> Iterator[FakeJev]:
    from sevn.decisions.jev import use_client

    client = FakeJev(answers={"inbound.injection": 0.0})
    use_client(client)
    yield client
    use_client(None)


class Lane:
    """One bot, one agent thread and one turn that messages can be added to."""

    def __init__(self, home: Path, bot_id: str, agent_id: str, thread_id: str, turn: str) -> None:
        self.home = home
        self.bot_id = bot_id
        self.agent_id = agent_id
        self.thread_id = thread_id
        self.turn_id = turn

    def say(self, text: str, **options: Any) -> str:
        options.setdefault("turn_id", self.turn_id)
        return seed_message(
            self.home, thread_id=self.thread_id, agent_id=self.agent_id, text=text, **options
        )

    def tool(self, name: str = "history.search") -> Callable[..., Awaitable[str]]:
        from sevn.memory.tools import memory_toolset
        from sevn.tools.history import history_toolset
        from sevn.tools.registry import TurnDeps

        deps = TurnDeps(bot_id=self.bot_id, agent_id=self.agent_id, turn_id=self.turn_id)
        tools = history_toolset(deps) | memory_toolset(deps)
        return cast("Callable[..., Awaitable[str]]", tools[name])


async def _turn(home: Path, agent: Any) -> str:
    return await insert_turn(
        home,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_id=mint_id("job_"),
        status="done",
        model_messages=[],
    )


async def _lane(home: Path, name: str = "Nimbus", *, bot_id: str | None = None) -> Lane:
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    owner = bot_id if bot_id is not None else (await BotService().create(name)).id
    agent = await AgentService().spawn(owner)
    return Lane(home, owner, agent.id, agent.thread_id, await _turn(home, agent))


@pytest.fixture
async def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lane:
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    return await _lane(tmp_path)


async def _ids(bot_id: str, query: str, limit: int = 20) -> list[str]:
    from sevn.tools.history import search

    return [hit.message_id for hit in await search(bot_id, query, limit=limit)]


async def _core(bot_id: str, query: str, **filters: Any) -> list[Any]:
    """Call the session-taking core the way later callers do."""
    from sevn.domain.session import open_session
    from sevn.tools import history

    core = getattr(history, "search_messages", None)
    assert core is not None, "no session-taking search"
    async with open_session() as session:
        return await core(session, bot_id, query, 20, **filters)


async def test_words_need_not_be_adjacent(lane: Lane) -> None:
    message_id = lane.say("the desk lamp is blue")
    assert await _ids(lane.bot_id, "blue desk") == [message_id]


async def test_limit_returns_best_not_oldest(lane: Lane) -> None:
    for index in range(27):
        lane.say(f"harbour note {index}", minute=index)
    best = [lane.say(f"harbour ferry {index}", minute=index) for index in range(27, 30)]
    assert await _ids(lane.bot_id, "ferry harbour", limit=3) == best[::-1]


async def test_tie_breaks_newest_first(lane: Lane) -> None:
    ids = [lane.say("water the fern", minute=index) for index in range(4)]
    assert await _ids(lane.bot_id, "fern") == ids[::-1]


async def test_other_bots_messages_never_returned(lane: Lane) -> None:
    other = await _lane(lane.home, "Cirrus")
    mine = lane.say("the violin case is red")
    theirs = other.say("the violin case is red")
    other.say("the violin bow is new")
    assert await _ids(lane.bot_id, "violin red") == [mine]
    assert await _ids(lane.bot_id, "bow violin") == [mine]
    assert theirs in await other.tool()("violin red")
    assert theirs not in await lane.tool()("violin red")
    # Naming the other bot's thread does not open it either.
    assert await _core(lane.bot_id, "violin", thread_id=other.thread_id) == []


async def test_hit_is_a_bounded_snippet(lane: Lane) -> None:
    from sevn.tools.history import search

    body = "filler words " * 800 + "harbour " + "filler words " * 800
    assert len(body) > 20_000
    lane.say(body)
    hits = await search(lane.bot_id, "harbour")
    assert len(hits) == 1
    assert len(hits[0].text) < 600
    assert "harbour" in hits[0].text
    assert hits[0].text.startswith("…") and hits[0].text.endswith("…")


async def test_snippet_without_spaces_is_still_bounded(lane: Lane) -> None:
    from sevn.tools.history import search

    lane.say("harbour " + "x" * 20_000)
    hits = await search(lane.bot_id, "harbour")
    assert hits[0].text.startswith("harbour x")
    assert len(hits[0].text.encode()) <= 1000 + len("…".encode())


async def test_snippet_length_is_a_caller_choice(lane: Lane) -> None:
    lane.say(" ".join(["harbour"] + [f"w{index}" for index in range(100)]))
    short = await _core(lane.bot_id, "harbour")
    longer = await _core(lane.bot_id, "harbour", snippet_tokens=48)
    assert len(short[0].text.split()) == 32
    assert len(longer[0].text.split()) == 48


async def test_limit_is_clamped(lane: Lane) -> None:
    for index in range(55):
        lane.say(f"harbour note {index}", minute=index)
    search = lane.tool()
    assert len((await search("harbour", 0)).splitlines()) == 1
    assert len((await search("harbour", -1)).splitlines()) == 1
    assert len((await search("harbour", 500)).splitlines()) == 50
    assert len((await search("harbour")).splitlines()) == 20


async def test_thread_filter_limits_to_one_thread(lane: Lane) -> None:
    sibling = await _lane(lane.home, bot_id=lane.bot_id)
    here = lane.say("the ferry leaves at nine", role="assistant")
    there = sibling.say("the ferry leaves at ten", minute=1)
    assert set(await _ids(lane.bot_id, "ferry")) == {here, there}
    hits = await _core(lane.bot_id, "ferry", thread_id=lane.thread_id)
    assert [(hit.message_id, hit.role) for hit in hits] == [(here, "assistant")]


async def test_excluded_turns_are_skipped(lane: Lane) -> None:
    from sevn.domain.agents import AgentService

    agent = await AgentService().get(lane.agent_id)
    recent = [await _turn(lane.home, agent) for _ in range(2)]
    old = lane.say("the ferry leaves at nine")
    for turn_id in recent:
        lane.say("the ferry leaves at ten", turn_id=turn_id)
    hits = await _core(lane.bot_id, "ferry", exclude_turn_ids=recent)
    assert [hit.message_id for hit in hits] == [old]
    assert len(await _core(lane.bot_id, "ferry")) == 3


async def test_hidden_messages_skipped_only_when_asked(lane: Lane) -> None:
    shown = lane.say("the ferry leaves at nine")
    quiet = lane.say("the ferry leaves at nine", minute=1, hidden=True)
    assert await _ids(lane.bot_id, "ferry") == [quiet, shown]
    assert [hit.message_id for hit in await _core(lane.bot_id, "ferry")] == [quiet, shown]
    hits = await _core(lane.bot_id, "ferry", include_hidden=False)
    assert [hit.message_id for hit in hits] == [shown]


async def test_history_read_still_returns_whole_message(lane: Lane) -> None:
    body = "harbour " + "filler words " * 800
    message_id = lane.say(body)
    assert await lane.tool("history.read")(message_id) == body


async def test_operator_query_returns_rows_not_error(lane: Lane) -> None:
    message_id = lane.say("an ab bcd near row")
    assert await _ids(lane.bot_id, '"ab" OR bcd* NEAR(') == [message_id]
    # Single letters are too short to search for; the word NEAR is an ordinary word.
    assert await _ids(lane.bot_id, '"a" OR b* NEAR(') == [message_id]


async def test_database_error_returns_no_rows(lane: Lane) -> None:
    lane.say("water the fern")
    with sqlite3.connect(lane.home / "sevn.db") as connection:
        connection.execute("DROP TABLE messages_fts")
    assert await _ids(lane.bot_id, "fern") == []


async def test_search_output_never_carries_a_secret(lane: Lane, _jev: FakeJev) -> None:
    with canary() as probe:
        body = f"the harbour gate code is {probe.value} until friday"
        lane.say(body)
        seed_memory(lane.home, lane.bot_id, body)
        for name in ("history.search", "memory.search"):
            found = await lane.tool(name)("gate harbour")
            assert "harbour gate" in found
            assert probe.value not in found
        assert len(_jev.requests) == 2
        assert probe.value not in dump_requests(_jev)
        # The test itself put the value in ``messages``.
        probe.assert_absent(probe.value, skip=("messages",))


async def test_snippet_never_leaves_part_of_a_secret(lane: Lane, _jev: FakeJev) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.secrets.backends import open_backend

    # Longer than one snippet: a window over the raw text would show a piece of it.
    pieces = [secrets.token_hex(6) for _ in range(40)]
    open_backend(Settings.load(), Paths.from_env()).set("test/cut", "-".join(pieces))
    lane.say("filler words " * 40 + "the harbour code " + "-".join(pieces) + " ends")
    found = await lane.tool()("harbour")
    assert "harbour code" in found
    assert len(found) < 600
    for text in (found, dump_requests(_jev)):
        assert [piece for piece in pieces if piece in text] == []


def test_core_takes_the_session_first() -> None:
    from sevn.memory import store
    from sevn.tools import history

    for module, name in ((store, "search_memories"), (history, "search_messages")):
        core = getattr(module, name, None)
        assert core is not None, f"no {name}"
        names = list(inspect.signature(core).parameters)
        assert names[:4] == ["session", "bot_id", "query", "limit"]


async def test_question_without_an_answer_finds_nothing(lane: Lane) -> None:
    lane.say("Do you know what the time is?")
    lane.say("We did that before the call, and it is done.")
    assert await _ids(lane.bot_id, "did we buy the accordion") == []
    assert await lane.tool()("what is the accordion for") == ""
    wanted = lane.say("The accordion is at my aunt's place.")
    assert await _ids(lane.bot_id, "what did we do with the accordion") == [wanted]


async def test_redacted_excerpt_starts_at_a_telling_word(
    lane: Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.tools import history

    monkeypatch.setattr(history, "redact_text", lambda text: text.replace("hush", "[redacted]"))
    lane.say("the hush " + "the filler " * 200 + "accordion lesson")
    (hit,) = await _core(lane.bot_id, "where is the accordion")
    assert "accordion lesson" in hit.text
