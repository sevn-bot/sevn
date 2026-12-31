"""Recall@k and nDCG@k on vectors worked out by hand."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

import pytest

pytestmark = pytest.mark.xfail(strict=False, reason="green after W3")


@pytest.fixture
def metrics() -> Any:
    assert find_spec("sevn.evals.retrieval") is not None, "there is no retrieval eval"
    from sevn.evals import retrieval

    return retrieval


@pytest.mark.parametrize(
    ("ranked", "relevant", "expected"),
    [
        (["x", "y"], {"a", "b"}, 0.0),
        ([], {"a"}, 0.0),
        (["x", "a", "y"], {"a", "b"}, 0.5),
        (["b", "x", "y", "z", "a"], {"a", "b"}, 1.0),
        # Sixth place is outside the top five.
        (["b", "v", "w", "x", "y", "a"], {"a", "b"}, 0.5),
    ],
)
def test_recall_at_5(metrics: Any, ranked: list[str], relevant: set[str], expected: float) -> None:
    assert metrics.recall_at_k(ranked, relevant, 5) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("ranked", "expected"),
    [
        # Ideal: 2/log2(2) + 1/log2(3) = 2.6309.
        (["a", "b"], 1.0),
        # 1/log2(2) + 2/log2(3) = 2.2619 over 2.6309.
        (["b", "a"], 0.8597),
        # 2/log2(3) = 1.2619 over 2.6309.
        (["x", "a"], 0.4796),
        (["x", "y"], 0.0),
        ([], 0.0),
        # The eleventh place does not count.
        ([*"klmnopqrst", "a"], 0.0),
    ],
)
def test_ndcg_at_10(metrics: Any, ranked: list[str], expected: float) -> None:
    assert metrics.ndcg_at_k(ranked, {"a": 2, "b": 1}, 10) == pytest.approx(expected, abs=1e-4)


def test_ndcg_ideal_counts_only_the_first_k(metrics: Any) -> None:
    grades = {f"d{index}": 1 for index in range(12)}
    assert metrics.ndcg_at_k([f"d{index}" for index in range(10)], grades, 10) == 1.0


def test_a_query_without_an_answer_scores_on_silence(metrics: Any) -> None:
    assert metrics.recall_at_k([], set(), 5) == 1.0
    assert metrics.recall_at_k(["a"], set(), 5) == 0.0
    assert metrics.ndcg_at_k([], {}, 10) == 1.0
    assert metrics.ndcg_at_k(["a"], {}, 10) == 0.0
