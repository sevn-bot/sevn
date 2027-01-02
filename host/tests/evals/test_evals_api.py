"""Read-only protocol methods ``evals.runs`` and ``evals.scores`` (plan 0095 D8).

Contract under test: ``sevn.api.evals`` registers both methods with
``mutating=False``; ``sevn.http`` serves them. Rows are inserted with the D5 columns.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from support.chat import error_body, load_modules, ok, request
from support.evals import evals_host, evals_toml, insert_run, insert_score

_RUN_FIELDS = {
    "id",
    "kind",
    "suite",
    "bot_id",
    "runtime",
    "model",
    "started_at",
    "finished_at",
    "status",
    "summary",
}
_SCORE_FIELDS = {
    "id",
    "run_id",
    "case",
    "turn_id",
    "evaluator",
    "score",
    "passed",
    "reason",
    "cost_usd",
    "trace_id",
}


def _seed(home: Path) -> dict[str, str]:
    now = datetime.now(UTC)
    return {
        "a_old": insert_run(
            home, bot_id="bot_a", suite="inbox", started_at=now - timedelta(days=3)
        ),
        "a_online": insert_run(
            home, bot_id="bot_a", kind="online", suite="online", started_at=now - timedelta(days=1)
        ),
        "a_new": insert_run(home, bot_id="bot_a", suite="inbox", started_at=now),
        "b": insert_run(home, bot_id="bot_b", suite="inbox", started_at=now),
        "decisions": insert_run(home, kind="decisions", suite="decisions", started_at=now),
    }


def test_evals_methods_are_registered_read_only() -> None:
    import sevn.http  # noqa: F401  (the served app imports every api module)
    from sevn.protocol.registry import _registry

    names = sorted(name for name in _registry if name.startswith("evals."))
    assert names == ["evals.runs", "evals.scores"]
    for name in names:
        assert _registry[name].spec.mutating is False, name


async def test_runs_filter_by_bot_and_kind_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.api.evals")
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        ids = _seed(tmp_path)
        frame, _ = await request(client, "evals.runs", {"bot_id": "bot_a"})
        body = ok(frame)
        assert [item["id"] for item in body["runs"]] == [
            ids["a_new"],
            ids["a_online"],
            ids["a_old"],
        ]
        assert set(body["runs"][0]) == _RUN_FIELDS
        assert body["runs"][0]["summary"]["cases"] == 1
        frame, _ = await request(client, "evals.runs", {"bot_id": "bot_a", "kind": "online"})
        assert [item["id"] for item in ok(frame)["runs"]] == [ids["a_online"]]
        frame, _ = await request(client, "evals.runs", {"kind": "decisions"})
        assert [item["id"] for item in ok(frame)["runs"]] == [ids["decisions"]]
        frame, _ = await request(client, "evals.runs", {"limit": 2})
        assert len(ok(frame)["runs"]) == 2
        frame, _ = await request(client, "evals.runs", {})
        assert len(ok(frame)["runs"]) == 5


async def test_runs_before_a_run_give_the_next_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-2300cf: pages cover every run once, also runs that started at the same moment."""
    load_modules("sevn.api.evals")
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        now = datetime.now(UTC)
        stored = {
            insert_run(tmp_path, bot_id="bot_a", started_at=now - timedelta(hours=index // 3))
            for index in range(7)
        }
        insert_run(tmp_path, bot_id="bot_b", started_at=now - timedelta(hours=1))
        seen: list[str] = []
        params: dict[str, object] = {"bot_id": "bot_a", "limit": 2}
        for _ in range(4):
            frame, _seq = await request(client, "evals.runs", params)
            seen.extend(item["id"] for item in ok(frame)["runs"])
            params["before"] = seen[-1]
        assert len(seen) == 7
        assert set(seen) == stored
        frame, _ = await request(client, "evals.runs", params)
        assert ok(frame)["runs"] == []
        frame, _ = await request(client, "evals.runs", {"before": "evr_missing"})
        assert error_body(frame)["code"] == "not_found"


@pytest.mark.parametrize(
    "params", [{"kind": "training"}, {"limit": 0}, {"limit": 100000}, {"extra": True}]
)
async def test_runs_rejects_invalid_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, object]
) -> None:
    load_modules("sevn.api.evals")
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        frame, _ = await request(client, "evals.runs", params)
        assert error_body(frame)["code"] == "invalid_params"


async def test_scores_for_one_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.api.evals")
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        run_id = insert_run(tmp_path, bot_id="bot_a")
        other = insert_run(tmp_path, bot_id="bot_a")
        insert_score(tmp_path, run_id, case="c1", evaluator="Contains", passed=True)
        insert_score(
            tmp_path, run_id, case="c2", evaluator="LLMJudge", score=0.4, passed=False, reason="no"
        )
        insert_score(tmp_path, other, case="c9")
        frame, _ = await request(client, "evals.scores", {"run_id": run_id})
        found = ok(frame)["scores"]
        assert {item["case"] for item in found} == {"c1", "c2"}
        assert set(found[0]) == _SCORE_FIELDS
        judged = next(item for item in found if item["case"] == "c2")
        assert judged["passed"] is False
        assert judged["score"] == pytest.approx(0.4)
        assert judged["reason"] == "no"


async def test_scores_for_an_unknown_run_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.api.evals")
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        frame, _ = await request(client, "evals.scores", {"run_id": "evr_missing"})
        assert error_body(frame)["code"] == "not_found"
