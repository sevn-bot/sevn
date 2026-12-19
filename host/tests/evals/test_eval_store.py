"""Eval store and reports (plan 0095 D5; K-MIG, K-CANARY).

Contract under test: migration ``*_evals`` (``0018_evals``, re-chained onto ``0017_device_grants``)
creating ``eval_runs`` and ``eval_scores`` with the D5 columns; ``sevn.evals.report``
(``write_report``, ``prune``) and the startup prune.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from support.botcore import arm_configured, upgrade_home
from support.evals import fake_key, insert_run, insert_score, reports_dir, runs, scores
from support.migrations import down_revision_of, revision_ending, script_head

_RUN_COLUMNS = {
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
_SCORE_COLUMNS = {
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


@pytest.fixture
async def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    arm_configured(monkeypatch, tmp_path)
    await upgrade_home(tmp_path)
    return tmp_path


def _columns(db: Path, table: str) -> dict[str, sqlite3.Row]:
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        return {row["name"]: row for row in connection.execute(f"PRAGMA table_info({table})")}


# --- K-MIG -----------------------------------------------------------------------------


def test_migrations_single_head() -> None:
    evals = revision_ending("_evals")
    assert script_head() == evals, "the evals migration is the one head (K-MIG)"
    ancestors: list[str] = []
    current = evals
    while current != "0001_initial":
        current = down_revision_of(current)
        ancestors.append(current)
    assert "0016_routines" in ancestors, "the evals migration chains after 0016_routines"


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    previous = down_revision_of(revision_ending("_evals"))
    path = tmp_path / "legacy.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, previous)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("""
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime, model, access,
                approval_policy, workspace_path, paused, can_create_bots, created_by,
                created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'ask', 'bots/fixture', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """)
        db.execute("""
            INSERT INTO routines (id, bot_id, name, schedule, timezone, text, status,
                paused_reason, created_at, updated_at)
            VALUES ('rtn_fixture','bot_fixture','Existing scan','0 8 * * *',
                'Europe/Amsterdam','Scan the inbox','paused','user',
                '2026-01-01 09:00:00','2026-01-01 09:00:00')
            """)
        db.execute("""
            INSERT INTO jobs (id, to_bot_id, origin, text, attachments, expects_reply, hop,
                status, routine_id, silent, created_at)
            VALUES ('job_fixture', 'bot_fixture', 'user', 'Scan the inbox', '[]', 1, 0,
                'done', 'rtn_fixture', 0, '2026-01-01 09:00:00')
            """)
        db.execute("""
            INSERT INTO decision_log (id, point, input_hash, state_redacted, answers,
                confidences, path, outcome, corrected_to, created_at)
            VALUES ('dec_fixture', 'message.route', 'abc', '{}', '{}', '{}', 'rule',
                'new_request', NULL, '2026-01-01 09:00:00')
            """)
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM bots WHERE id='bot_fixture'").fetchone() == ("Fixture",)
        assert db.execute(
            "SELECT text, status FROM routines WHERE id='rtn_fixture'"
        ).fetchone() == (
            "Scan the inbox",
            "paused",
        )
        assert db.execute("SELECT status FROM jobs WHERE id='job_fixture'").fetchone() == ("done",)
        assert db.execute("SELECT outcome FROM decision_log WHERE id='dec_fixture'").fetchone() == (
            "new_request",
        )
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"eval_runs", "eval_scores"} <= tables
    command.downgrade(config, previous)
    with sqlite3.connect(path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert db.execute("SELECT name FROM bots WHERE id='bot_fixture'").fetchone() == ("Fixture",)
    assert not ({"eval_runs", "eval_scores"} & tables), "downgrade drops the eval tables"


# --- tables ----------------------------------------------------------------------------


async def test_eval_tables_have_the_d5_columns(home: Path) -> None:
    db = home / "sevn.db"
    run_cols = _columns(db, "eval_runs")
    score_cols = _columns(db, "eval_scores")
    assert set(run_cols) == _RUN_COLUMNS
    assert set(score_cols) == _SCORE_COLUMNS
    assert run_cols["bot_id"]["notnull"] == 0
    for nullable in ("turn_id", "score", "passed", "cost_usd", "trace_id"):
        assert score_cols[nullable]["notnull"] == 0, nullable
    for required in ("run_id", "case", "evaluator"):
        assert score_cols[required]["notnull"] == 1, required


async def test_eval_run_kind_is_an_enum(home: Path) -> None:
    for kind in ("offline", "online", "decisions"):
        insert_run(home, kind=kind)
    with pytest.raises(sqlite3.IntegrityError):
        insert_run(home, kind="training")
    assert sorted(row["kind"] for row in runs(home)) == ["decisions", "offline", "online"]


async def test_store_models_map_the_tables(home: Path) -> None:
    from sevn.store.models import EvalRun, EvalScore

    assert EvalRun.__tablename__ == "eval_runs"
    assert EvalScore.__tablename__ == "eval_scores"


# --- reports ---------------------------------------------------------------------------


async def test_write_report_writes_json_and_markdown(home: Path) -> None:
    from sevn.evals.report import write_report

    run_id = insert_run(
        home,
        suite="inbox",
        bot_id="bot_alpha",
        summary={"cases": 2, "passed": 1, "failed": 1, "score": 0.5},
    )
    insert_score(home, run_id, case="says_done", evaluator="Contains", passed=True, reason="")
    insert_score(
        home, run_id, case="writes_file", evaluator="FileExists", passed=False, reason="missing"
    )
    json_path, md_path = await write_report(run_id)
    assert json_path == reports_dir(home) / f"{run_id}.json"
    assert md_path == reports_dir(home) / f"{run_id}.md"
    body = json.loads(json_path.read_text(encoding="utf-8"))
    assert body["run_id"] == run_id
    assert body["kind"] == "offline"
    assert body["suite"] == "inbox"
    assert body["bot_id"] == "bot_alpha"
    assert body["summary"] == {"cases": 2, "passed": 1, "failed": 1, "score": 0.5}
    rows = {(item["case"], item["evaluator"]): item for item in body["scores"]}
    assert rows[("says_done", "Contains")]["passed"] is True
    assert rows[("writes_file", "FileExists")]["passed"] is False
    assert rows[("writes_file", "FileExists")]["reason"] == "missing"
    markdown = md_path.read_text(encoding="utf-8")
    for text in ("inbox", "says_done", "writes_file", "Contains", "FileExists"):
        assert text in markdown


async def test_the_report_shows_an_evaluator_error_as_an_error(home: Path) -> None:
    """MC-f1128f: skipped checks are not stored, so a row without a result is an error."""
    from sevn.evals.report import write_report

    run_id = insert_run(home)
    insert_score(
        home, run_id, evaluator="JevJudge", passed=None, reason="judge-jev error: no verdict"
    )
    _json_path, markdown = await write_report(run_id)
    (line,) = [
        item for item in markdown.read_text(encoding="utf-8").splitlines() if "JevJudge" in item
    ]
    assert "| error |" in line
    assert "skipped" not in line


async def test_write_report_for_an_unknown_run_is_refused(home: Path) -> None:
    from sevn.evals.errors import EvalsError
    from sevn.evals.report import write_report

    with pytest.raises(EvalsError, match="unknown eval run"):
        await write_report("evr_missing")
    assert not reports_dir(home).exists() or not any(reports_dir(home).iterdir())


async def test_report_scrubs_reasons(home: Path) -> None:
    from sevn.evals.report import write_report
    from support.canary import canary

    key = fake_key()
    with canary() as probe:
        run_id = insert_run(home)
        insert_score(home, run_id, reason=f"saw {probe.value} and {key}", passed=False)
        json_path, md_path = await write_report(run_id)
        for path in (json_path, md_path):
            text = path.read_text(encoding="utf-8")
            assert probe.value not in text, path.name
            assert key not in text, path.name
        probe.assert_absent(probe.value)


# --- retention -------------------------------------------------------------------------


async def test_prune_drops_runs_older_than_90_days(home: Path) -> None:
    from sevn.evals.report import prune, write_report

    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    old = insert_run(home, started_at=now - timedelta(days=91))
    edge = insert_run(home, started_at=now - timedelta(days=89))
    fresh = insert_run(home, started_at=now - timedelta(days=1))
    for run_id in (old, edge, fresh):
        insert_score(home, run_id)
        await write_report(run_id)
    removed = await prune(now=now)
    assert removed == 1
    assert {row["id"] for row in runs(home)} == {edge, fresh}
    assert {row["run_id"] for row in scores(home)} == {edge, fresh}
    assert not (reports_dir(home) / f"{old}.json").exists()
    assert not (reports_dir(home) / f"{old}.md").exists()
    assert (reports_dir(home) / f"{fresh}.json").exists()


async def test_prune_with_nothing_old_is_a_no_op(home: Path) -> None:
    from sevn.evals.report import prune

    insert_run(home)
    assert await prune() == 0
    assert len(runs(home)) == 1


def test_host_startup_prunes_old_eval_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from support.http_app import running_app

    arm_configured(monkeypatch, tmp_path)
    asyncio.run(upgrade_home(tmp_path))
    old = insert_run(tmp_path, started_at=datetime.now(UTC) - timedelta(days=120))
    fresh = insert_run(tmp_path)
    with running_app(tmp_path, monkeypatch):
        remaining = {row["id"] for row in runs(tmp_path)}
    assert old not in remaining
    assert fresh in remaining


async def test_the_hourly_retention_loop_prunes_eval_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MC-477a54: a host left running keeps pruning, not only at startup."""
    from sevn import http

    pruned = asyncio.Event()
    calls: list[int] = []

    async def counting_prune() -> int:
        calls.append(1)
        if len(calls) >= 2:
            pruned.set()
        return 0

    class _Nothing:
        async def prune(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(http, "prune_eval_runs", counting_prune)
    monkeypatch.setattr(http, "_RETAIN_EVERY_S", 0.01)
    loop_task = asyncio.create_task(http._retain_loop(_Nothing(), _Nothing()))  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    try:
        await asyncio.wait_for(pruned.wait(), 5)
    finally:
        loop_task.cancel()
    assert len(calls) >= 2
