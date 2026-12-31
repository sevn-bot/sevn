"""Score memory and history search on labelled queries, without a model.

Each dataset is loaded into a scratch database that is deleted afterwards. The host database
only receives the finished run and its scores. Three rankers are compared:

- ``ranked``: the search the bot's tools and prompts use.
- ``legacy``: the search it replaced, kept here so the comparison outlives the old code. The
  whole query is one phrase, and the oldest matches come first.
- ``recall_turn``: the recall memories one turn would add to its prompt for the query.
"""

from __future__ import annotations

import asyncio
import math
import shutil
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import text as sql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sevn.config import MemorySettings, Settings
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.evals.decisions import EvalOutcome
from sevn.evals.errors import DatasetError
from sevn.evals.export import export_run
from sevn.evals.report import DETAILS, write_report
from sevn.evals.retrieval_data import (
    SUITE,
    UNANSWERED,
    QueryClass,
    RetrievalDataset,
    RetrievalQuery,
    RetrievalRef,
    discover_retrieval,
    load_retrieval_dataset,
)
from sevn.evals.runlock import work_root
from sevn.log import logger
from sevn.memory.recall import select_recall
from sevn.memory.store import search_memories
from sevn.paths import Paths
from sevn.store.db import async_engine, upgrade, utcnow
from sevn.store.models import Agent, Bot, EvalRun, EvalScore, Memory, Message, Thread, Turn
from sevn.tools.history import search_messages

RECALL_AT = 5
NDCG_AT = 10
OVERALL = "overall"
ANSWERED = "with an answer"
"""Groups of the result table beside the classes: all queries, and those that have an answer."""

_RECALL = f"recall@{RECALL_AT}"
_NDCG = f"ndcg@{NDCG_AT}"
RANKED_RECALL, RANKED_NDCG = f"ranked/{_RECALL}", f"ranked/{_NDCG}"
LEGACY_RECALL, LEGACY_NDCG = f"legacy/{_RECALL}", f"legacy/{_NDCG}"
TURN_HIT = "recall_turn/hit"

_RECALL_DEFAULT = 0.80
_EMBEDDINGS_OVERALL = 0.80
_EMBEDDINGS_PARAPHRASE = 0.50
_OWNER_QUERIES = 50
_NEWEST = datetime(2026, 1, 1, tzinfo=UTC)

_LEGACY_MEMORIES = sql(
    "SELECT memories.id FROM memories JOIN memories_fts ON memories_fts.id = memories.id "
    "WHERE memories.bot_id = :bot_id AND memories_fts MATCH :query "
    "ORDER BY memories.created_at LIMIT :limit"
)
_LEGACY_MESSAGES = sql(
    "SELECT messages.id FROM messages_fts JOIN messages ON messages.id = messages_fts.id "
    "JOIN threads ON threads.id = messages.thread_id "
    "WHERE threads.bot_id = :bot_id AND messages_fts MATCH :query "
    "ORDER BY messages.created_at, messages.id LIMIT :limit"
)

type Scores = dict[str, float]
type Table = dict[str, Scores]
type Gates = dict[str, dict[str, object]]


@dataclass(frozen=True, slots=True)
class RetrievalOutcome(EvalOutcome):
    """The run, its mean scores per class, and what they decide."""

    table: Table = field(default_factory=dict[str, Scores])
    gates: Gates = field(default_factory=dict[str, dict[str, object]])


@dataclass(frozen=True, slots=True)
class _Result:
    """What each ranker returned for one query. It holds ids, never text."""

    dataset: RetrievalDataset
    query: RetrievalQuery
    ranked: list[str]
    legacy: list[str]
    injected: list[str] | None
    """Added by one turn. ``None`` in a conversation: a turn selects memories only."""
    whole: bool
    leaked: bool
    error: str | None
    scores: Scores


def run_retrieval(datasets: Sequence[RetrievalDataset]) -> RetrievalOutcome:
    """Score ``datasets`` when ``evals_on`` is set, and store the run. Otherwise do nothing."""
    if not Settings.load().decisions.evals_on:
        return RetrievalOutcome(disabled=True, path=None)
    _refuse_twins(datasets)
    outcome = asyncio.run(_run(datasets))
    logger.info("retrieval evals wrote a report")
    return outcome


def _refuse_twins(datasets: Sequence[RetrievalDataset]) -> None:
    """Scores are stored under the dataset's name, so two of one name would be merged."""
    names: set[str] = set()
    for dataset in datasets:
        if dataset.name in names:
            raise DatasetError(
                "invalid_dataset", f"two retrieval datasets are named {dataset.name}; rename one"
            )
        names.add(dataset.name)


# --- metrics --------------------------------------------------------------------------


def recall_at_k(ranked: Sequence[str], relevant: Collection[str], k: int) -> float:
    """The share of the relevant rows in the first ``k``. With none, 1.0 for an empty result."""
    if not relevant:
        return 0.0 if ranked else 1.0
    return len(set(ranked[:k]) & set(relevant)) / len(relevant)


def ndcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int) -> float:
    """How close the first ``k`` are to the best order, from 0 to 1.

    A row counts its grade divided by log2(place + 1). With no relevant row, an empty result
    scores 1.0.
    """
    if not grades:
        return 0.0 if ranked else 1.0
    best = _dcg(sorted(grades.values(), reverse=True)[:k])
    return _dcg([grades.get(item, 0) for item in ranked[:k]]) / best


def _dcg(gains: Sequence[int]) -> float:
    return sum(gain / math.log2(place + 1) for place, gain in enumerate(gains, start=1))


# --- run ------------------------------------------------------------------------------


async def _run(datasets: Sequence[RetrievalDataset]) -> RetrievalOutcome:
    run_id = new_id("evr_")
    started = utcnow()
    results: list[_Result] = []
    folder = work_root() / run_id
    try:
        for index, dataset in enumerate(datasets):
            async with _scratch(folder / f"{index}.db", dataset) as session:
                results.extend([await _ask(session, dataset, query) for query in dataset.queries])
    finally:
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
    table = _table(results)
    gates = _gates(results, table)
    path = await _store(run_id, started, results, table, gates)
    return RetrievalOutcome(disabled=False, path=path, run_id=run_id, table=table, gates=gates)


async def _ask(session: AsyncSession, dataset: RetrievalDataset, query: RetrievalQuery) -> _Result:
    error: str | None = None
    try:
        ranked = await _ranked(session, dataset, query)
    except SQLAlchemyError as exc:
        # The kind only: the exception text holds the query.
        ranked, error = [], type(exc).__name__
    try:
        legacy = await _legacy(session, dataset, query)
    except SQLAlchemyError as exc:
        # A broken baseline must not pass for one that finds nothing.
        legacy, error = [], error or type(exc).__name__
    scores = {
        RANKED_RECALL: recall_at_k(ranked, query.relevant, RECALL_AT),
        RANKED_NDCG: ndcg_at_k(ranked, query.relevant, NDCG_AT),
        LEGACY_RECALL: recall_at_k(legacy, query.relevant, RECALL_AT),
        LEGACY_NDCG: ndcg_at_k(legacy, query.relevant, NDCG_AT),
    }
    injected: list[str] | None = None
    whole = False
    if dataset.corpus.memories:
        # The defaults, whatever this host is set to: the gate is about them.
        report = await select_recall(session, query.bot, query.text, (), MemorySettings())
        injected, whole = list(report.injected), report.mode == "whole"
        if report.mode == "error":
            error = error or "recall_turn"
        if query.kind in UNANSWERED:
            scores[TURN_HIT] = 0.0 if injected else 1.0
        else:
            pinned = {row.id for row in dataset.corpus.memories if row.tier == "pinned"}
            scores[TURN_HIT] = 1.0 if query.answers & (pinned | set(injected)) else 0.0
    rows = (*dataset.corpus.memories, *dataset.corpus.messages)
    own = {row.id for row in rows if row.bot == query.bot}
    leaked = not own.issuperset((*ranked, *(injected or ())))
    return _Result(dataset, query, ranked, legacy, injected, whole, leaked, error, scores)


async def _ranked(
    session: AsyncSession, dataset: RetrievalDataset, query: RetrievalQuery
) -> list[str]:
    if dataset.corpus.memories:
        return [row.id for row in await search_memories(session, query.bot, query.text, NDCG_AT)]
    hits = await search_messages(session, query.bot, query.text, NDCG_AT)
    return [hit.message_id for hit in hits]


async def _legacy(
    session: AsyncSession, dataset: RetrievalDataset, query: RetrievalQuery
) -> list[str]:
    phrase = '"' + query.text.strip().replace('"', '""') + '"'
    statement = _LEGACY_MEMORIES if dataset.corpus.memories else _LEGACY_MESSAGES
    rows = await session.scalars(
        statement, {"bot_id": query.bot, "query": phrase, "limit": NDCG_AT}
    )
    return [str(row) for row in rows]


# --- scratch database -----------------------------------------------------------------


@asynccontextmanager
async def _scratch(path: Path, dataset: RetrievalDataset) -> AsyncGenerator[AsyncSession]:
    """A session on a new database at ``path`` that holds only this corpus."""
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite+aiosqlite:///{path}"
    await upgrade(url)
    engine = async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            await _fill(session, dataset)
            yield session
    finally:
        await engine.dispose()


async def _fill(session: AsyncSession, dataset: RetrievalDataset) -> None:
    corpus = dataset.corpus
    for bot in sorted({row.bot for row in (*corpus.memories, *corpus.messages)}):
        session.add(_bot(bot))
    await session.flush()
    for memory in corpus.memories:
        when = _NEWEST - timedelta(days=memory.age)
        session.add(
            Memory(
                id=memory.id,
                bot_id=memory.bot,
                text=memory.text,
                tier=memory.tier,
                origin="bot",
                revision=1,
                created_at=when,
                updated_at=when,
            )
        )
        await session.execute(
            sql("INSERT INTO memories_fts (id, text) VALUES (:id, :text)"),
            {"id": memory.id, "text": memory.text},
        )
    for thread, bot in sorted({(row.thread, row.bot) for row in corpus.messages}):
        # A lane is an agent, its thread and at least one turn. All three share the name.
        session.add(_agent(thread, bot))
        await session.flush()
        session.add(Thread(id=thread, bot_id=bot, agent_id=thread, kind="lane", summary=""))
        await session.flush()
        session.add(_turn(thread))
    await session.flush()
    session.add_all(
        Message(
            id=message.id,
            thread_id=message.thread,
            turn_id=message.thread,
            agent_id=message.thread,
            role=message.role,
            author=message.role,
            parts=[{"type": "text", "text": message.text}],
            created_at=_NEWEST + timedelta(minutes=message.order),
        )
        for message in corpus.messages
    )
    await session.commit()


def _bot(bot: str) -> Bot:
    return Bot(
        id=bot,
        name=bot,
        title="",
        scope="",
        instructions="",
        avatar="",
        runtime="pydantic_ai",
        model="none",
        access="workspace",
        approval_policy="ask",
        workspace_path="",
        paused=False,
        can_create_bots=False,
        created_by="user",
        created_at=_NEWEST,
        updated_at=_NEWEST,
    )


def _agent(lane: str, bot: str) -> Agent:
    return Agent(
        id=lane,
        bot_id=bot,
        thread_id=lane,
        title="",
        summary="",
        status="idle",
        runtime="pydantic_ai",
        isolation="shared",
        created_at=_NEWEST,
        last_activity_at=_NEWEST,
    )


def _turn(lane: str) -> Turn:
    return Turn(
        id=lane,
        agent_id=lane,
        thread_id=lane,
        job_ids=[],
        status="done",
        model="none",
        usage={},
        started_at=_NEWEST,
    )


# --- results --------------------------------------------------------------------------


def _table(results: Sequence[_Result]) -> Table:
    """Mean scores of each class, of all queries, and of the queries that have an answer."""
    groups: dict[str, list[_Result]] = {}
    for kind in sorted({result.query.kind for result in results}):
        groups[kind] = [result for result in results if result.query.kind == kind]
    groups[OVERALL] = list(results)
    groups[ANSWERED] = [result for result in results if result.query.relevant]
    return {name: _means(group) for name, group in groups.items() if group}


def _means(results: Sequence[_Result]) -> Scores:
    found: Scores = {}
    for key in (RANKED_RECALL, RANKED_NDCG, LEGACY_RECALL, LEGACY_NDCG, TURN_HIT):
        values = [result.scores[key] for result in results if key in result.scores]
        if values:
            found[key] = sum(values) / len(values)
    return found


def _gates(results: Sequence[_Result], table: Table) -> Gates:
    """What the numbers decide. No gate changes a setting."""
    classes = {name: row for name, row in table.items() if name not in (OVERALL, ANSWERED)}
    worse = [
        name for name, row in classes.items() if _above(row[LEGACY_RECALL], row[RANKED_RECALL])
    ]
    overall = table.get(OVERALL, {})
    better = _above(overall.get(RANKED_NDCG, 0.0), overall.get(LEGACY_NDCG, 0.0))
    errors = sum(1 for result in results if result.error is not None)
    leaks = sum(1 for result in results if result.leaked)
    # A class that no dataset holds has nothing to miss.
    exact = [
        classes[name][RANKED_RECALL] == 1.0
        for name in ("operators", "cross_bot")
        if name in classes
    ]
    held = table.get(ANSWERED, {}).get(TURN_HIT)
    return {
        "ranked_beats_legacy": {
            "status": _verdict(better and not worse),
            "worse_classes": worse,
        },
        "safety": {
            "status": _verdict(all(exact) and errors == 0 and leaks == 0),
            "errors": errors,
            "leaks": leaks,
        },
        "recall_default": {
            "status": "not evaluated"
            if held is None
            else _verdict(not _above(_RECALL_DEFAULT, held)),
            "value": held,
            "threshold": _RECALL_DEFAULT,
        },
        "embeddings_trigger": _embeddings(results),
    }


def _above(score: float, other: float) -> bool:
    """Higher by more than the rounding error of a mean."""
    return score - other > 1e-9


def _verdict(passed: bool) -> str:
    return "pass" if passed else "fail"


def _embeddings(results: Sequence[_Result]) -> dict[str, object]:
    """Whether word search is weak enough to propose embeddings: on both sets, or not at all."""
    bundled = [result for result in results if result.dataset.source == "bundled"]
    owner = [result for result in results if result.dataset.source == "owner"]
    labelled = sum(1 for result in owner if result.query.relevant)
    status = "not evaluated"
    if bundled and labelled >= _OWNER_QUERIES:
        status = "triggered" if _weak(bundled) and _weak(owner) else "not triggered"
    return {
        "status": status,
        "bundled_weak": _weak(bundled) if bundled else None,
        "owner_weak": _weak(owner) if owner else None,
        "owner_queries": labelled,
        "owner_queries_needed": _OWNER_QUERIES,
    }


def _weak(results: Sequence[_Result]) -> bool:
    table = _table(results)
    paraphrase = table.get("paraphrase", {}).get(RANKED_RECALL, 1.0)
    return (
        table[OVERALL][RANKED_RECALL] < _EMBEDDINGS_OVERALL or paraphrase < _EMBEDDINGS_PARAPHRASE
    )


async def _store(
    run_id: str, started: datetime, results: Sequence[_Result], table: Table, gates: Gates
) -> Path:
    """Write the run to the host database, its report files and the exporter."""
    await upgrade(f"sqlite+aiosqlite:///{Paths.from_env().db}")
    turns = [result for result in results if result.injected is not None]
    async with open_session() as session:
        session.add(
            EvalRun(
                id=run_id,
                kind="offline",
                suite=SUITE,
                bot_id=None,
                runtime="fts5",
                model="none",
                started_at=started,
                finished_at=utcnow(),
                status="done",
                summary={
                    "cases": len(results),
                    "score": table.get(OVERALL, {}).get(RANKED_RECALL),
                    "overall": table.get(OVERALL, {}),
                    "gates": gates,
                    DETAILS: {
                        "classes": table,
                        "recall_turn": {
                            "turns": len(turns),
                            "whole": sum(1 for result in turns if result.whole),
                            "injected": sum(len(result.injected or ()) for result in turns),
                            "unlabelled": sum(
                                len(set(result.injected or ()) - result.query.relevant.keys())
                                for result in turns
                            ),
                        },
                        "queries": [_row(result) for result in results],
                    },
                },
            )
        )
        await session.flush()
        for name in dict.fromkeys(result.dataset.name for result in results):
            own = _table([result for result in results if result.dataset.name == name])
            session.add_all(
                EvalScore(
                    id=new_id("evs_"),
                    run_id=run_id,
                    case=name,
                    evaluator=f"{key}/{kind}",
                    score=value,
                    reason="",
                )
                for kind, scores in own.items()
                if kind not in (OVERALL, ANSWERED)
                for key, value in scores.items()
            )
        await session.commit()
    path, _markdown = await write_report(run_id)
    await export_run(run_id)
    return path


def _row(result: _Result) -> dict[str, object]:
    return {
        "dataset": result.dataset.name,
        "id": result.query.id,
        "class": result.query.kind,
        "ranked": result.ranked,
        "legacy": result.legacy,
        "injected": result.injected,
        "error": result.error,
        "scores": result.scores,
    }


__all__ = [
    "ANSWERED",
    "LEGACY_NDCG",
    "LEGACY_RECALL",
    "OVERALL",
    "RANKED_NDCG",
    "RANKED_RECALL",
    "TURN_HIT",
    "QueryClass",
    "RetrievalOutcome",
    "RetrievalRef",
    "discover_retrieval",
    "load_retrieval_dataset",
    "ndcg_at_k",
    "recall_at_k",
    "run_retrieval",
]
