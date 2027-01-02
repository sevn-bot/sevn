"""The query builder turns any text into a safe FTS5 expression."""

from __future__ import annotations

import importlib
import importlib.util
import re
import sqlite3
from types import ModuleType

import pytest


def _fts() -> ModuleType:
    assert importlib.util.find_spec("sevn.store.fts") is not None, "no query builder"
    return importlib.import_module("sevn.store.fts")


def _index(*rows: str) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE VIRTUAL TABLE notes USING fts5(id UNINDEXED, text, tokenize = 'unicode61')"
    )
    connection.executemany(
        "INSERT INTO notes(id, text) VALUES (?, ?)",
        [(str(index), row) for index, row in enumerate(rows)],
    )
    return connection


def _found(connection: sqlite3.Connection, match: str) -> list[str]:
    rows = connection.execute("SELECT id FROM notes WHERE notes MATCH ? ORDER BY id", (match,))
    return [str(row[0]) for row in rows]


def test_terms_split_fold_and_dedupe() -> None:
    assert _fts().terms("Café, CAFÉ & tea-time!") == ["café", "tea", "time"]


def test_short_terms_dropped_and_cap_at_16() -> None:
    fts = _fts()
    assert fts.terms("a bc d ef") == ["bc", "ef"]
    words = [f"word{index}" for index in range(40)]
    assert fts.terms(" ".join(words)) == words[:16]


def test_match_query_quotes_every_term_and_adds_phrase() -> None:
    fts = _fts()
    assert fts.match_query("blue desk lamp") == '"blue" OR "desk" OR "lamp" OR "blue desk lamp"'
    assert fts.match_query("Blue") == '"blue"'


@pytest.mark.parametrize(
    "query",
    [
        'blue " lamp',
        "blue* lamp",
        "blue: lamp",
        "-blue lamp",
        "(blue lamp",
        "blue) lamp",
        "^blue lamp",
        "NEAR(blue lamp)",
        "blue AND NOT lamp",
        "text:blue lamp",
        '"blue lamp',
        'blue" OR text:"lamp',
        "blue\x00lamp",
        "{id text}: blue + lamp",
    ],
)
def test_operators_never_survive(query: str) -> None:
    match = _fts().match_query(query)
    assert match is not None
    assert re.fullmatch(r'"[^\W_]+( [^\W_]+)*"( OR "[^\W_]+( [^\W_]+)*")*', match)
    # As plain words, either one matches. As operators, one row or none would.
    assert _found(_index("a blue door", "a lamp", "a chair"), match) == ["0", "1"]


@pytest.mark.parametrize("query", ["", "   ", '"', "*:-()^", "a", "_", "\n\t"])
def test_empty_and_punctuation_only_give_none(query: str) -> None:
    assert _fts().match_query(query) is None


@pytest.mark.parametrize(
    ("query", "stored"),
    [
        ("cafe", "the café"),
        ("CAFÉ", "the cafe"),
        ("cafe\u0301", "the café"),
        ("Straße", "die straße"),
        ("STRAẞE", "die Straße"),
        ("ΟΔΟΣ", "η οδος"),
        # "Moscow" in Russian, upper then lower case. Escaped: some letters look Latin.
        ("\u041c\u041e\u0421\u041a\u0412\u0410", "\u043c\u043e\u0441\u043a\u0432\u0430"),
    ],
)
def test_folding_agrees_with_the_index(query: str, stored: str) -> None:
    match = _fts().match_query(query)
    assert match is not None
    assert _found(_index(stored), match) == ["0"]


def test_clip_cuts_at_a_character_boundary() -> None:
    fts = _fts()
    assert fts.clip("é" * 5, 10) == "é" * 5
    assert fts.clip("é" * 6, 11) == "é" * 5 + "…"


def test_common_words_do_not_qualify_a_row() -> None:
    fts = _fts()
    assert fts.telling_terms("what is the colour of our kettle") == ["colour", "kettle"]
    match = fts.match_query("what is the colour of our kettle")
    assert match == '"colour" OR "kettle" OR "what is the colour of our kettle"'
    rows = _index("the roof is old", "what we do is our own thing", "a kettle", "colour chart")
    assert _found(rows, match) == ["2", "3"]


@pytest.mark.parametrize(
    ("query", "kept"),
    [
        ("Wo ist denn unser Reisepass?", ["reisepass"]),
        ("die Leiter und das Seil", ["leiter", "seil"]),
        ("Hast du das für mich notiert, Lötkolben", ["notiert", "lötkolben"]),
        ("Où est notre échelle ?", ["échelle"]),
        ("est-ce que tu as la perceuse", ["perceuse"]),
        ("¿Dónde está nuestra escalera?", ["escalera"]),
        ("donde esta la escalera", ["escalera"]),
        ("didn't we've they're isn't ladder", ["ladder"]),
        # A language without a list keeps every word.
        ("gdzie jest nasza drabina", ["gdzie", "jest", "nasza", "drabina"]),
    ],
)
def test_common_words_of_several_languages(query: str, kept: list[str]) -> None:
    assert _fts().telling_terms(query) == kept


@pytest.mark.parametrize(
    "word",
    # Each is a function word in one listed language and names a thing in another one.
    ["car", "may", "bin", "hat", "man", "son", "sea", "war", "été", "ai", "eu", "dos", "fur"],
)
def test_a_word_with_a_meaning_elsewhere_is_never_common(word: str) -> None:
    assert _fts().telling_terms(word) == [word]


def test_only_common_words_match_as_a_phrase() -> None:
    fts = _fts()
    rows = _index("tickets for the who", "who has the tickets", "the roof")
    assert _found(rows, fts.match_query("the who")) == ["0"]
    assert _found(rows, fts.match_query("who")) == ["0", "1"]
