"""The bundled retrieval datasets, the owner's own, the gates and the command."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured, secrets_toml, upgrade_home
from support.canary import canary
from support.chat import connected, load_modules, ok, request
from support.evals import runs
from support.repo import repo_root

_BUNDLED = repo_root() / "host" / "evals" / "retrieval"
_TINY = repo_root() / "host" / "tests" / "fixtures" / "retrieval" / "tiny.yaml"
_CLASSES = {
    "keyword",
    "multi",
    "phrase",
    "fold",
    "operators",
    "paraphrase",
    "negative",
    "cross_bot",
}
_OPERATORS = ('"', "*", ":", "-", "(", ")", "^", "+")
_KEYWORDS = {"AND", "OR", "NOT", "NEAR"}


@pytest.fixture
def retrieval() -> Any:
    assert find_spec("sevn.evals.retrieval") is not None, "there is no retrieval eval"
    from sevn.evals import retrieval

    return retrieval


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    arm_configured(monkeypatch, tmp_path, secrets_toml("[decisions]\nevals_on = true\n"))
    asyncio.run(upgrade_home(tmp_path))
    yield tmp_path


@pytest.fixture
def bundled(retrieval: Any) -> list[Any]:
    files = sorted(_BUNDLED.glob("*.yaml"))
    assert files, "there are no bundled retrieval datasets"
    return [retrieval.load_retrieval_dataset(path) for path in files]


def _cli(*args: str) -> Any:
    from sevn.cli import app
    from typer.testing import CliRunner

    return CliRunner().invoke(app, list(args))


def _words(text: str) -> set[str]:
    """Every word of ``text``. ``terms`` alone stops after the 16 a query may use."""
    from sevn.store.fts import terms

    return {term for part in text.split() for term in terms(part)}


def _own(home: Path, name: str, text: str) -> Path:
    path = home / "evals" / "datasets" / "retrieval" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_bundled_size_and_classes(bundled: list[Any]) -> None:
    count = Counter(query.kind for data in bundled for query in data.queries)
    assert sum(count.values()) >= 60
    assert set(count) == _CLASSES
    assert count["paraphrase"] >= 6 and count["operators"] >= 6
    assert sum(1 for data in bundled if data.corpus.memories) == 2
    assert sum(1 for data in bundled if data.corpus.messages) == 1


def test_bundled_labels_belong_to_the_querying_bot(bundled: list[Any]) -> None:
    for data in bundled:
        owner = {row.id: row.bot for row in [*data.corpus.memories, *data.corpus.messages]}
        for query in data.queries:
            assert all(owner[item] == query.bot for item in query.relevant), query.id
            assert bool(query.relevant) == (query.kind not in {"negative", "cross_bot"}), query.id
            if query.relevant:
                assert 2 in query.relevant.values(), query.id


def test_bundled_paraphrase_shares_no_word_with_its_answer(bundled: list[Any]) -> None:
    from sevn.store.fts import terms

    checked = 0
    for data in bundled:
        text = {row.id: row.text for row in [*data.corpus.memories, *data.corpus.messages]}
        for query in data.queries:
            if query.kind != "paraphrase":
                continue
            checked += 1
            for item, grade in query.relevant.items():
                shared = set(terms(query.text)) & _words(text[item])
                assert grade == 1 or not shared, (query.id, shared)
    assert checked >= 6


def test_bundled_operator_queries_hold_an_operator(bundled: list[Any]) -> None:
    for data in bundled:
        for query in data.queries:
            if query.kind == "operators":
                assert any(char in query.text for char in _OPERATORS) or _KEYWORDS & set(
                    query.text.split()
                ), query.id


def test_bundled_cross_bot_answers_exist_for_another_bot_only(bundled: list[Any]) -> None:
    """The asking bot has no row with a word of the query, so any row returned is a leak."""
    from sevn.store.fts import terms

    for data in bundled:
        rows = [*data.corpus.memories, *data.corpus.messages]
        for query in data.queries:
            if query.kind != "cross_bot":
                continue
            wanted = set(terms(query.text))
            shared = {row.bot for row in rows if len(wanted & _words(row.text)) >= 2}
            assert shared and query.bot not in shared, query.id
            assert not any(row.bot == query.bot and wanted & _words(row.text) for row in rows), (
                query.id
            )


def test_bundled_memory_sets_are_over_the_size_rule(bundled: list[Any]) -> None:
    """Below it a turn carries every memory, and the per-turn selection is not measured."""
    from sevn.config import MemorySettings

    limit = MemorySettings().recall_whole_budget
    for data in bundled:
        for bot in {query.bot for query in data.queries} if data.corpus.memories else ():
            size = sum(
                len(row.text.encode())
                for row in data.corpus.memories
                if row.bot == bot and row.tier == "recall"
            )
            assert size > limit, (data.name, bot, size)


def test_dataset_with_a_secret_is_refused(home: Path, retrieval: Any) -> None:
    from sevn.evals.errors import DatasetError

    with canary() as probe:
        body = _TINY.read_text(encoding="utf-8").replace("brass key", probe.value)
        path = _own(home, "mine", body)
        with pytest.raises(DatasetError) as refused:
            retrieval.load_retrieval_dataset(path)
        assert refused.value.code == "secret_in_dataset"
        assert probe.value not in str(refused.value)
        result = _cli("evals", "run", "retrieval")
        assert result.exit_code == 2
        assert probe.value not in result.output
    assert runs(home) == []


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("{answer: 2, old: 1}", "{missing: 2}", "missing"),
        ("{answer: 2, old: 1}", "{foreign: 2}", "foreign"),
        ("{answer: 2, old: 1}", "{answer: 3}", "queries"),
        ("{answer: 2, old: 1}", "{}", "q-phrase"),
        ("{answer: 2, old: 1}", "{old: 1}", "q-phrase"),
        ("relevant: {}}", "relevant: {answer: 1}}", "q-negative"),
        ("class: phrase", "class: other", "queries"),
        ("id: answer", "id: old", "old"),
        ("id: q-multi", "id: q-phrase", "q-phrase"),
        ("id: q-multi", 'id: "a whole sentence"', "queries"),
        ("corpus:", "corpora:", "corpus"),
    ],
)
def test_invalid_dataset_names_the_place(
    home: Path, retrieval: Any, old: str, new: str, message: str
) -> None:
    from sevn.evals.errors import DatasetError

    text = _TINY.read_text(encoding="utf-8")
    assert old in text
    with pytest.raises(DatasetError) as refused:
        retrieval.load_retrieval_dataset(_own(home, "bad", text.replace(old, new, 1)))
    assert refused.value.code == "invalid_dataset"
    assert message in str(refused.value)


def test_command_prints_both_rankers_and_the_gates(home: Path) -> None:
    result = _cli("evals", "run", "retrieval")
    assert result.exit_code == 0, result.output
    header = next(line for line in result.output.splitlines() if "class" in line)
    for column in ("ranked recall@5", "ranked ndcg@10", "legacy recall@5", "legacy ndcg@10"):
        assert column in header
    for name in (*sorted(_CLASSES), "overall", "with an answer"):
        assert any(line.startswith(name) for line in result.output.splitlines()), name
    for gate in ("ranked_beats_legacy", "safety", "recall_default", "embeddings_trigger"):
        assert f"{gate}: " in result.output
    assert "embeddings_trigger: not evaluated" in result.output
    assert "safety: pass" in result.output
    (row,) = runs(home)
    assert f"{row['id']}.json" in result.output
    shown = _cli("evals", "report")
    assert shown.exit_code == 0 and "ranked/recall@5/keyword" in shown.output


def test_a_leaking_case_exits_1(home: Path) -> None:
    # The asking bot has a row that matches, so the search does return something.
    _own(
        home,
        "leaky",
        _TINY.read_text(encoding="utf-8").replace('"brass vault"', '"brass island"'),
    )
    result = _cli("evals", "run", "retrieval")
    assert result.exit_code == 1, result.output
    assert "safety: fail" in result.output


def test_evals_off_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arm_configured(monkeypatch, tmp_path, secrets_toml())
    result = _cli("evals", "run", "retrieval")
    assert result.exit_code == 0 and "evals disabled" in result.output
    assert not (tmp_path / "evals").exists()


def test_embeddings_gate_needs_fifty_owner_queries(home: Path, retrieval: Any) -> None:
    lines = "\n".join(
        f'  - {{id: q{index}, class: paraphrase, bot: a, text: "wholly unlike{index}", '
        "relevant: {m1: 2}}"
        for index in range(50)
    )
    corpus = (
        'corpus:\n  memories:\n    - {id: m1, bot: a, text: "the kiln seal", age: 1}\nqueries:\n'
    )
    bundled = [ref for ref in retrieval.discover_retrieval() if ref.source == "bundled"]
    assert bundled

    def gate(body: str) -> dict[str, Any]:
        _own(home, "mine", corpus + body)
        loaded = [
            retrieval.load_retrieval_dataset(ref.path) for ref in retrieval.discover_retrieval()
        ]
        return dict(retrieval.run_retrieval(loaded).gates["embeddings_trigger"])

    assert gate(lines.rsplit("\n", 1)[0])["status"] == "not evaluated"
    # The bundled paraphrase answers share no word with their query, so only the owner's
    # queries can keep the gate shut.
    assert gate(lines)["status"] == "triggered"
    assert gate(lines.replace("wholly", "kiln"))["status"] == "not triggered"


def test_list_shows_retrieval_datasets(home: Path) -> None:
    own = _own(home, "mine", _TINY.read_text(encoding="utf-8"))
    result = _cli("evals", "list")
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert f"mine\tretrieval:owner\t{own}" in lines
    assert sum(1 for line in lines if "\tretrieval:bundled\t" in line) == 3
    assert any(line.startswith("starter\tbundled\t") for line in lines)
    # A filter names a bot or a skill, and these datasets belong to neither.
    assert "retrieval:" not in _cli("evals", "list", "--bot", "bot_x").output


def test_decisions_suite_still_runs(home: Path) -> None:
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client

    assert _BUNDLED.is_dir()
    use_client(FakeJev())
    try:
        assert _cli("evals", "run", "decisions").exit_code == 0
        assert _cli("evals", "run", "unknown").exit_code == 2
    finally:
        use_client(None)


async def test_runs_method_lists_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retrieval: Any
) -> None:
    load_modules("sevn.http")
    monkeypatch.setenv("SEVN_DECISIONS__EVALS_ON", "true")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        await asyncio.to_thread(retrieval.run_retrieval, [retrieval.load_retrieval_dataset(_TINY)])
        listed = ok((await request(client, "evals.runs", {}))[0])["runs"]
        assert [(row["kind"], row["suite"]) for row in listed] == [("offline", "retrieval")]
        # The ranked ids of every query stay in the report: a page of runs must fit a frame.
        assert set(listed[0]["summary"]) == {"cases", "score", "overall", "gates"}
