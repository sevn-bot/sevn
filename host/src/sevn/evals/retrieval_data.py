"""Retrieval datasets: an invented corpus and labelled queries over it, one YAML file each.

``corpus.memories`` or ``corpus.messages`` holds the rows, and ``queries`` name the rows that
answer them: grade 2 is the answer, grade 1 is related. Ids are plain names, because reports
show them. Files are bundled in ``host/evals/retrieval/`` or the owner's own in
``$SEVN_HOME/evals/datasets/retrieval/``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from sevn.evals.datasets import bundled_root, dataset_files, invalid_dataset, read_dataset
from sevn.memory.store import Tier
from sevn.paths import Paths

type RetrievalSource = Literal["bundled", "owner"]
type QueryClass = Literal[
    "keyword", "multi", "phrase", "fold", "operators", "paraphrase", "negative", "cross_bot"
]
type _Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
type _Text = Annotated[str, Field(min_length=1)]

SUITE = "retrieval"
UNANSWERED: frozenset[QueryClass] = frozenset({"negative", "cross_bot"})
"""Classes whose queries have no answer the asking bot may see: the right result is none."""
_FROZEN = ConfigDict(extra="forbid", frozen=True)


class CorpusMemory(BaseModel):
    """One memory. ``age`` is in days."""

    model_config = _FROZEN

    id: _Id
    bot: _Id
    text: _Text
    tier: Tier = "recall"
    age: int = Field(default=0, ge=0, le=36_500)


class CorpusMessage(BaseModel):
    """One conversation message. ``order`` is its place in time over all threads."""

    model_config = _FROZEN

    id: _Id
    bot: _Id
    thread: _Id
    role: Literal["user", "assistant"]
    text: _Text
    order: int = Field(ge=0, le=1_000_000)


class Corpus(BaseModel):
    model_config = _FROZEN

    memories: tuple[CorpusMemory, ...] = ()
    messages: tuple[CorpusMessage, ...] = ()

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if bool(self.memories) == bool(self.messages):
            raise ValueError("a corpus holds either memories or messages")
        _unique(row.id for row in (*self.memories, *self.messages))
        owners = {(row.thread, row.bot) for row in self.messages}
        _unique(thread for thread, _bot in owners)
        return self


class RetrievalQuery(BaseModel):
    model_config = _FROZEN

    id: _Id
    kind: QueryClass = Field(alias="class")
    bot: _Id
    text: _Text
    relevant: dict[_Id, Literal[1, 2]]

    @property
    def answers(self) -> set[str]:
        return {item for item, grade in self.relevant.items() if grade == 2}


class _File(BaseModel):
    model_config = _FROZEN

    corpus: Corpus
    queries: tuple[RetrievalQuery, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _labels(self) -> Self:
        _unique(query.id for query in self.queries)
        owner = {row.id: row.bot for row in (*self.corpus.memories, *self.corpus.messages)}
        for query in self.queries:
            if bool(query.relevant) == (query.kind in UNANSWERED):
                wanted = "no" if query.kind in UNANSWERED else "a"
                raise ValueError(f"query {query.id}: class {query.kind} takes {wanted} label")
            if query.relevant and not query.answers:
                raise ValueError(f"query {query.id}: no label has grade 2, the answer")
            for item in query.relevant:
                if owner.get(item) != query.bot:
                    raise ValueError(f"query {query.id}: {item} is not a row of bot {query.bot}")
        return self


@dataclass(frozen=True, slots=True)
class RetrievalDataset:
    """A loaded dataset file."""

    name: str
    source: RetrievalSource
    corpus: Corpus
    queries: tuple[RetrievalQuery, ...]


@dataclass(frozen=True, slots=True)
class RetrievalRef:
    """A dataset file and where it came from."""

    path: Path
    source: RetrievalSource


def load_retrieval_dataset(path: Path) -> RetrievalDataset:
    """Read, scan and validate one dataset file. Raises ``DatasetError``."""
    data = read_dataset(path)
    try:
        body = _File.model_validate(data)
    except ValidationError as exc:
        raise invalid_dataset(path, exc) from exc
    source = "bundled" if path.parent == bundled_root(SUITE) else "owner"
    return RetrievalDataset(path.stem, source, body.corpus, body.queries)


def discover_retrieval() -> list[RetrievalRef]:
    """The bundled files, then the owner's, without loading them."""
    bundled = bundled_root(SUITE)
    own = Paths.from_env().home / "evals" / "datasets" / SUITE
    found = [] if bundled is None else [RetrievalRef(p, "bundled") for p in dataset_files(bundled)]
    return [*found, *(RetrievalRef(path, "owner") for path in dataset_files(own))]


def _unique(ids: Iterable[str]) -> None:
    seen: set[str] = set()
    for item in ids:
        if item in seen:
            raise ValueError(f"duplicate id {item}")
        seen.add(item)


__all__ = [
    "SUITE",
    "UNANSWERED",
    "QueryClass",
    "RetrievalDataset",
    "RetrievalQuery",
    "RetrievalRef",
    "discover_retrieval",
    "load_retrieval_dataset",
]
