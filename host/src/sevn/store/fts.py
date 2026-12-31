"""Turn free text into a safe FTS5 query, and bound the text a search returns."""

from __future__ import annotations

import re
import unicodedata

from sevn.store.common_words import COMMON_WORDS

MIN_TERM_CHARS = 2
MAX_TERMS = 16
_TERM = re.compile(r"[^\W_]+")


def terms(text: str) -> list[str]:
    """The distinct words of ``text`` in order: runs of letters and digits, case-folded.

    Words under ``MIN_TERM_CHARS`` are dropped and at most ``MAX_TERMS`` are kept.
    """
    found: dict[str, None] = {}
    for run in _TERM.finditer(unicodedata.normalize("NFC", text)):
        term = _fold(run.group())
        if len(term) < MIN_TERM_CHARS:
            continue
        found[term] = None
        if len(found) == MAX_TERMS:
            break
    return list(found)


def telling_terms(text: str) -> list[str]:
    """The terms of ``text`` that say what it is about: all but the function words."""
    return [term for term in terms(text) if term not in COMMON_WORDS]


def match_query(text: str) -> str | None:
    """The FTS5 expression for ``text``: any telling term matches, the whole phrase ranks higher.

    A row that shares only function words with ``text`` does not match, unless ``text`` has no
    other words: then the row must hold them as a phrase.

    Terms hold letters and digits only and are always quoted, so no operator, column
    filter or prefix star in ``text`` reaches SQLite. ``None`` when no term is left:
    the search has no rows, never all of them.
    """
    found = terms(text)
    if not found:
        return None
    branches = dict.fromkeys([*telling_terms(text), " ".join(found)])
    return " OR ".join(f'"{branch}"' for branch in branches)


def clip(text: str, max_bytes: int) -> str:
    """Cut ``text`` to ``max_bytes`` of UTF-8 at a character boundary, marked with ``…``.

    Redact first: a cut can leave part of a secret that redaction no longer knows.
    """
    body = text.encode("utf-8")
    if len(body) <= max_bytes:
        return text
    return body[:max_bytes].decode("utf-8", errors="ignore") + "…"


def _fold(word: str) -> str:
    # The index folds character by character. ``str.casefold`` turns ß into ss, which the
    # index does not, so a word such as "Straße" would never match its own row.
    return "".join(_fold_char(char) for char in word)


def _fold_char(char: str) -> str:
    for folded in (char.casefold(), char.lower()):
        if len(folded) == 1:
            return folded
    return char
