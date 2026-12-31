"""A retrieval eval run: scratch database, rankers, stored scores, and no model."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured, secrets_toml, upgrade_home
from support.canary import canary, model_request_payloads, reset_model_requests
from support.chat import fetch_all
from support.evals import reports_dir, runs, scores, work_dir
from support.repo import repo_root

_TINY = repo_root() / "host" / "tests" / "fixtures" / "retrieval" / "tiny.yaml"
_CLASSES = {"phrase", "multi", "operators", "negative", "cross_bot"}


@pytest.fixture
def retrieval() -> Any:
    assert find_spec("sevn.evals.retrieval") is not None, "there is no retrieval eval"
    from sevn.evals import retrieval

    return retrieval


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    arm_configured(monkeypatch, tmp_path, secrets_toml("[decisions]\nevals_on = true\n"))
    asyncio.run(upgrade_home(tmp_path))
    reset_model_requests()
    yield tmp_path


def _run(retrieval: Any, *paths: Path) -> Any:
    return retrieval.run_retrieval([retrieval.load_retrieval_dataset(path) for path in paths])


def _query(outcome: Any, query_id: str) -> dict[str, Any]:
    body = json.loads(outcome.path.read_text(encoding="utf-8"))
    (found,) = [item for item in body["queries"] if item["id"] == query_id]
    return found


def test_run_writes_one_row_and_its_scores(home: Path, retrieval: Any) -> None:
    outcome = _run(retrieval, _TINY)
    (row,) = runs(home)
    assert outcome.run_id == row["id"] and outcome.disabled is False
    assert (row["kind"], row["suite"], row["runtime"], row["model"], row["bot_id"]) == (
        "offline",
        "retrieval",
        "fts5",
        "none",
        None,
    )
    assert row["status"] == "done" and row["summary"]["cases"] == 5
    stored = scores(home, row["id"])
    names = {item["evaluator"] for item in stored}
    assert names == {
        *(f"ranked/recall@5/{name}" for name in _CLASSES),
        *(f"ranked/ndcg@10/{name}" for name in _CLASSES),
        *(f"legacy/recall@5/{name}" for name in _CLASSES),
        *(f"legacy/ndcg@10/{name}" for name in _CLASSES),
        *(f"recall_turn/hit/{name}" for name in _CLASSES),
    }
    assert {(item["case"], item["reason"], item["turn_id"]) for item in stored} == {
        ("tiny", "", None)
    }
    assert outcome.path == reports_dir(home) / f"{row['id']}.json"
    assert outcome.path.with_suffix(".md").is_file()


def test_rankers_differ_where_the_case_was_built_to_separate_them(
    home: Path, retrieval: Any
) -> None:
    outcome = _run(retrieval, _TINY)
    phrase = _query(outcome, "q-phrase")
    assert phrase["ranked"] == ["answer", "old"]
    assert phrase["legacy"] == ["old", "answer"]
    apart = _query(outcome, "q-multi")
    assert apart["ranked"] == ["apart"] and apart["legacy"] == []
    by_name = {item["evaluator"]: item["score"] for item in scores(home)}
    assert by_name["ranked/recall@5/multi"] == 1.0
    assert by_name["legacy/recall@5/multi"] == 0.0
    assert by_name["ranked/ndcg@10/phrase"] == 1.0
    assert by_name["legacy/ndcg@10/phrase"] == pytest.approx(0.8597, abs=1e-4)
    # Nothing found is the right answer for these two.
    assert by_name["ranked/recall@5/negative"] == by_name["ranked/recall@5/cross_bot"] == 1.0


def test_messages_are_searched_in_a_conversation_corpus(
    home: Path, retrieval: Any, tmp_path: Path
) -> None:
    path = tmp_path / "talk.yaml"
    path.write_text(
        """\
corpus:
  messages:
    - {id: m1, bot: a, thread: t1, role: user, text: "the kiln needs a new door seal", order: 1}
    - {id: m2, bot: a, thread: t1, role: assistant, text: "ordered the kiln seal today", order: 2}
    - {id: m3, bot: b, thread: t2, role: user, text: "kiln seal arrived", order: 3}
queries:
  - {id: q1, class: multi, bot: a, text: "kiln door", relevant: {m1: 2, m2: 1}}
""",
        encoding="utf-8",
    )
    outcome = _run(retrieval, path)
    query = _query(outcome, "q1")
    assert query["ranked"] == ["m1", "m2"] and query["legacy"] == []
    assert not [item for item in scores(home) if item["evaluator"].startswith("recall_turn")]
    assert outcome.gates["recall_default"]["status"] == "not evaluated"


def test_the_host_tables_are_not_read_or_changed(home: Path, retrieval: Any) -> None:
    from sevn.domain.bots import BotService
    from support.retrieval import seed_memory

    bot = asyncio.run(BotService().create("Nimbus"))
    seed_memory(home, bot.id, "tea shop island ferry quarterly budget")
    before = [tuple(row) for row in fetch_all(home, "SELECT * FROM memories")]
    outcome = _run(retrieval, _TINY)
    assert _query(outcome, "q-negative")["ranked"] == []
    assert [tuple(row) for row in fetch_all(home, "SELECT * FROM memories")] == before
    assert fetch_all(home, "SELECT id FROM messages") == []
    assert len(fetch_all(home, "SELECT id FROM bots")) == 1


def test_scratch_files_are_removed_also_after_an_error(
    home: Path, retrieval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(retrieval, _TINY)
    assert not work_dir(home).exists() or not list(work_dir(home).iterdir())

    async def broken(*_args: object, **_kwargs: object) -> list[object]:
        raise RuntimeError("stop")

    monkeypatch.setattr(retrieval, "search_memories", broken)
    with pytest.raises(RuntimeError, match="stop"):
        _run(retrieval, _TINY)
    assert not list(work_dir(home).iterdir())
    assert len(runs(home)) == 1


def test_a_search_error_fails_the_safety_gate(
    home: Path, retrieval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    real = retrieval.search_memories

    async def fragile(session: Any, bot_id: str, query: str, limit: int) -> Any:
        if "*" in query:
            raise OperationalError("SELECT", {"query": query}, Exception("syntax"))
        return await real(session, bot_id, query, limit)

    assert _run(retrieval, _TINY).gates["safety"]["status"] == "pass"
    monkeypatch.setattr(retrieval, "search_memories", fragile)
    outcome = _run(retrieval, _TINY)
    assert outcome.gates["safety"]["status"] == "fail"
    assert _query(outcome, "q-operators")["error"] == "OperationalError"
    assert "island*" not in outcome.path.read_text(encoding="utf-8")


def test_a_failed_legacy_query_fails_the_safety_gate(
    home: Path, retrieval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it, a broken baseline would look like one that finds nothing."""
    from sqlalchemy import text

    broken = text("SELECT missing FROM memories WHERE :bot_id = :query LIMIT :limit")
    monkeypatch.setattr(retrieval, "_LEGACY_MEMORIES", broken)
    outcome = _run(retrieval, _TINY)
    assert outcome.gates["safety"]["status"] == "fail"
    assert outcome.gates["safety"]["errors"] == 5
    assert _query(outcome, "q-multi")["error"] == "OperationalError"


def test_equal_means_are_not_worse_by_a_rounding_error(retrieval: Any) -> None:
    thirds = [[1, 1 / 3, 1], [1, 1, 1 / 3]]
    low, high = sorted(sum(values) / 3 for values in thirds)
    assert low < high
    row = {
        retrieval.RANKED_RECALL: low,
        retrieval.LEGACY_RECALL: high,
        retrieval.RANKED_NDCG: high,
        retrieval.LEGACY_NDCG: low,
    }
    gate = retrieval._gates([], {"multi": row, retrieval.OVERALL: row})["ranked_beats_legacy"]
    # Equal recall is not worse, and equal ndcg is not better.
    assert gate == {"status": "fail", "worse_classes": []}


def test_two_datasets_with_one_name_are_refused(home: Path, retrieval: Any, tmp_path: Path) -> None:
    from sevn.evals.errors import DatasetError

    twin = tmp_path / "other" / "tiny.yaml"
    twin.parent.mkdir()
    twin.write_text(_TINY.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(DatasetError, match="two retrieval datasets are named tiny") as refused:
        _run(retrieval, _TINY, twin)
    assert refused.value.code == "invalid_dataset"
    assert runs(home) == []


def test_no_model_is_called_and_no_text_is_reported(home: Path, retrieval: Any) -> None:
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client

    jev = FakeJev()
    use_client(jev)
    try:
        with canary() as probe:
            outcome = _run(retrieval, _TINY)
            for text in ("tea shop", "brass vault", "ferry"):
                probe.assert_absent_from(text, "logs", "events")
    finally:
        use_client(None)
    assert model_request_payloads() == [] and jev.requests == []
    stored = json.dumps([runs(home), scores(home)], default=str)
    for report in (outcome.path, outcome.path.with_suffix(".md")):
        stored += report.read_text(encoding="utf-8")
    for text in ("tea shop", "brass", "ferry", "budget"):
        assert text not in stored


def test_recall_turn_uses_the_default_selection(home: Path, retrieval: Any, tmp_path: Path) -> None:
    """Over the size rule a turn gets the memories that share two words, not all of them."""
    filler = "\n".join(
        f'    - {{id: f{index}, bot: a, text: "filler{index} {"z" * 95}", age: 9}}'
        for index in range(60)
    )
    path = tmp_path / "large.yaml"
    path.write_text(
        f"""\
corpus:
  memories:
{filler}
    - {{id: hit, bot: a, text: "water the orchid on Mondays", age: 3}}
    - {{id: weak, bot: a, text: "the tulip sleeps in winter", age: 3}}
    - {{id: always, bot: a, tier: pinned, text: "answer in French", age: 3}}
queries:
  - {{id: q1, class: multi, bot: a, text: "when to water my orchid", relevant: {{hit: 2}}}}
  - {{id: q2, class: keyword, bot: a, text: "is a tulip thirsty", relevant: {{weak: 2}}}}
  - {{id: q3, class: keyword, bot: a, text: "French or German", relevant: {{always: 2}}}}
  - {{id: q4, class: negative, bot: a, text: "book a dentist", relevant: {{}}}}
""",
        encoding="utf-8",
    )
    outcome = _run(retrieval, path)
    by_name = {item["evaluator"]: item["score"] for item in scores(home)}
    assert by_name["recall_turn/hit/multi"] == 1.0
    # One shared word is not enough; a pinned memory is in every prompt.
    assert by_name["recall_turn/hit/keyword"] == 0.5
    assert by_name["recall_turn/hit/negative"] == 1.0
    gate = outcome.gates["recall_default"]
    assert gate["value"] == pytest.approx(2 / 3) and gate["status"] == "fail"


def test_evals_off_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retrieval: Any
) -> None:
    arm_configured(monkeypatch, tmp_path, secrets_toml())
    asyncio.run(upgrade_home(tmp_path))
    outcome = _run(retrieval, _TINY)
    assert outcome.disabled is True and outcome.path is None
    assert runs(tmp_path) == []
    assert not work_dir(tmp_path).exists()
