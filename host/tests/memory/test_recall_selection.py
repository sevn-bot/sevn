"""Which recall memories a turn adds: size rule, ranking, thresholds, budget, fallback."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured, upgrade_home
from support.retrieval import seed_memory


async def _bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from sevn.domain.bots import BotService

    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    return (await BotService().create("Nimbus")).id


async def _select(bot_id: str, text: str, shown: Collection[str] = (), **settings: object) -> Any:
    from sevn.config import MemorySettings
    from sevn.domain.session import open_session
    from sevn.memory.recall import select_recall

    async with open_session() as session:
        return await select_recall(
            session, bot_id, text, set(shown), MemorySettings.model_validate(settings)
        )


def _filler(home: Path, bot_id: str, count: int = 60) -> list[str]:
    """Over 4 KB of recall memories that share no word with the test messages."""
    return [
        seed_memory(home, bot_id, f"filler{index} " + "z" * 95, minute=index)
        for index in range(count)
    ]


async def test_small_recall_tier_is_sent_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    ids = [seed_memory(tmp_path, bot_id, "é" * 1024, minute=minute) for minute in (0, 1)]
    report = await _select(bot_id, "nothing in common")
    assert report.mode == "whole"
    assert list(report.injected) == ids
    assert (report.budget_bytes, report.used_bytes) == (4096, 4096)
    # One more byte is over the size rule: sizes are UTF-8 bytes, not characters.
    seed_memory(tmp_path, bot_id, "x", minute=2)
    assert (await _select(bot_id, "nothing in common")).mode == "none"


async def test_whole_tier_adds_only_what_the_lane_has_not_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    first = seed_memory(tmp_path, bot_id, "first", minute=0)
    second = seed_memory(tmp_path, bot_id, "second", minute=1)
    report = await _select(bot_id, "hello", {first})
    assert (report.mode, list(report.injected)) == ("whole", [second])


async def test_large_tier_selects_top_k_by_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    lamp = seed_memory(tmp_path, bot_id, "the desk lamp takes a blue bulb", minute=100)
    train = seed_memory(tmp_path, bot_id, "the Lyon train leaves at nine", minute=101)
    for minute in range(10):
        body = f"the desk and the train are mentioned in passing, note {minute}"
        seed_memory(tmp_path, bot_id, body, minute=200 + minute)
    report = await _select(bot_id, "which blue bulb for the desk lamp, and which Lyon train")
    assert report.mode == "query"
    assert set(report.injected[:2]) == {lamp, train}
    assert len(report.injected) == 5
    assert report.candidates == 12
    assert [record.id for record in report.selected] == list(report.injected)
    assert report.used_bytes == sum(len(item.text.encode()) for item in report.selected) <= 1024
    assert report.budget_bytes == 1024


async def test_min_terms_filters_single_word_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    seed_memory(tmp_path, bot_id, "coffee before meetings", minute=100)
    report = await _select(bot_id, "please draft coffee supplier contract today")
    assert (report.mode, report.injected, report.skipped) == ("none", (), ())
    assert report.candidates == 1


async def test_weaker_matches_never_hide_a_qualifying_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Short memories sharing one word outrank a long one sharing both, on every turn."""
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    for index in range(120):
        seed_memory(tmp_path, bot_id, "orchid" if index % 2 else "watering", minute=200 + index)
    padding = " ".join(f"pad{index}" for index in range(60))
    wanted = seed_memory(tmp_path, bot_id, f"orchid {padding} watering", minute=100)
    report = await _select(bot_id, "orchid watering")
    assert (report.mode, report.injected) == ("query", (wanted,))
    # The work stays bounded, and the weaker matches still do not qualify.
    assert report.candidates == 50


async def test_a_single_word_message_needs_one_shared_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    wanted = seed_memory(tmp_path, bot_id, "coffee before meetings", minute=100)
    assert (await _select(bot_id, "coffee?")).injected == (wanted,)


async def test_shared_words_count_wherever_they_stand_and_whatever_their_accents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index ignores accents and reads the whole memory, so the threshold must too."""
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    padding = " ".join(f"pad{index}" for index in range(30))
    late = seed_memory(tmp_path, bot_id, f"{padding} orchid watering", minute=100)
    accents = seed_memory(tmp_path, bot_id, "le café près du musée", minute=101)
    assert (await _select(bot_id, "orchid watering schedule")).injected == (late,)
    assert (await _select(bot_id, "cafe musee tomorrow")).injected == (accents,)


async def test_budget_skips_whole_memories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    big = "orchid watering schedule " + "b" * 875
    later = "orchid watering " + "c" * 284
    small = "orchid watering " + "d" * 60 + " " + "e" * 30
    first = seed_memory(tmp_path, bot_id, big, minute=100)
    second = seed_memory(tmp_path, bot_id, later, minute=101)
    third = seed_memory(tmp_path, bot_id, small, minute=102)
    assert (len(big), len(later), len(small)) == (900, 300, 107)
    # The best match takes 900 of 1,024 bytes. The next does not fit and is not cut; a third does.
    report = await _select(bot_id, "orchid watering schedule")
    assert report.mode == "query"
    assert (report.injected, report.skipped) == ((first, third), (second,))
    assert [item.text for item in report.selected] == [big, small]
    assert report.used_bytes == 1007
    # Too big for any turn: listed as skipped, and the ones behind it still go in.
    huge = seed_memory(tmp_path, bot_id, "tulip bulbs " + "f" * 1100, minute=103)
    fits = seed_memory(tmp_path, bot_id, "tulip bulbs in the shed " + "g" * 1000, minute=104)
    report = await _select(bot_id, "tulip bulbs")
    assert (report.injected, report.skipped) == ((fits,), (huge,))


async def test_shown_ids_are_not_selected_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    ids = [
        seed_memory(tmp_path, bot_id, f"orchid watering note {index}", minute=100 + index)
        for index in range(70)
    ]
    shown: set[str] = set()
    # More matches than one search considers: the later ones are still reached.
    for _ in range(14):
        report = await _select(bot_id, "orchid watering", shown)
        assert len(report.injected) == 5
        assert shown.isdisjoint(report.injected)
        shown.update(report.injected)
    assert shown == set(ids)
    report = await _select(bot_id, "orchid watering", shown)
    assert (report.mode, report.injected) == ("none", ())


@pytest.mark.parametrize("text", ["", "   ", "?!", "a"])
async def test_empty_message_falls_back_to_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    from sevn.memory.store import MemoryStore

    bot_id = await _bot(tmp_path, monkeypatch)
    ids = _filler(tmp_path, bot_id)
    # An edit counts as recent; the creation time does not decide.
    await MemoryStore().update_text(ids[0], "edited just now", revision=None)
    report = await _select(bot_id, text)
    assert report.mode == "fallback"
    assert report.injected == (ids[0], ids[-1], ids[-2])
    assert (await _select(bot_id, text)).injected == report.injected
    assert (await _select(bot_id, text, {ids[0]})).injected == (ids[-1], ids[-2], ids[-3])


async def test_fallback_breaks_ties_by_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    ids = [seed_memory(tmp_path, bot_id, f"{index} " + "z" * 900) for index in range(5)]
    report = await _select(bot_id, "", recall_turn_budget=4000)
    assert list(report.injected) == sorted(ids)[:3]
    # The budget holds for the fallback too.
    report = await _select(bot_id, "")
    assert list(report.injected) == sorted(ids)[:1]
    assert list(report.skipped) == sorted(ids)[1:3]


async def test_other_bots_memories_never_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.bots import BotService

    bot_id = await _bot(tmp_path, monkeypatch)
    other = (await BotService().create("Other")).id
    _filler(tmp_path, bot_id)
    theirs = {
        seed_memory(tmp_path, other, "orchid watering on Mondays", minute=500 + index)
        for index in range(3)
    }
    query = await _select(bot_id, "orchid watering")
    fallback = await _select(bot_id, "")
    assert (query.mode, query.candidates) == ("none", 0)
    assert theirs.isdisjoint(fallback.injected)
    # The other bot's size never counts either: its own three memories are a small tier.
    assert (await _select(other, "hello")).mode == "whole"


async def test_pinned_never_counted_in_recall_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    for index in range(60):
        seed_memory(tmp_path, bot_id, f"orchid watering {index} " + "p" * 40, tier="pinned")
    wanted = seed_memory(tmp_path, bot_id, "orchid watering on Mondays " + "q" * 200, minute=100)
    # The recall tier alone is small, whatever the pinned tier holds.
    assert (await _select(bot_id, "hello there")).mode == "whole"
    _filler(tmp_path, bot_id)
    # Sixty better pinned matches do not push the recall memory out of the search.
    report = await _select(bot_id, "orchid watering")
    assert report.injected == (wanted,)
    assert report.candidates == 1


async def test_selection_error_reports_error_and_selects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.log import logger
    from sevn.memory import recall
    from sqlalchemy.exc import OperationalError

    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)

    async def broken(*_args: object, **_kwargs: object) -> list[object]:
        raise OperationalError("SELECT", {"query": "orchid watering"}, Exception("no index"))

    monkeypatch.setattr(recall, "search_recall", broken)
    logs: list[str] = []
    sink = logger.add(lambda message: logs.append(str(message)))
    try:
        report = await _select(bot_id, "orchid watering")
    finally:
        logger.remove(sink)
    assert (report.mode, report.injected, report.selected) == ("error", (), ())
    assert len(logs) == 1
    assert "orchid" not in logs[0]


async def test_common_words_alone_never_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    seed_memory(tmp_path, bot_id, "what is left of the paint is in the attic", minute=100)
    report = await _select(bot_id, "what is the best chess opening")
    assert (report.mode, report.injected, report.candidates) == ("none", (), 0)
    # Nor does a message of common words only, and it is not one without words either.
    for text in ("what is it", "what", "and then?"):
        report = await _select(bot_id, text)
        assert (report.mode, report.injected, report.candidates) == ("none", (), 0)


async def test_one_telling_word_and_a_common_one_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = await _bot(tmp_path, monkeypatch)
    _filler(tmp_path, bot_id)
    wanted = seed_memory(tmp_path, bot_id, "the gazette is edited by Marta", minute=100)
    report = await _select(bot_id, "who edits the gazette")
    assert report.injected == (wanted,)
