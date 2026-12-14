"""Decision evals on the shared reporting and export path (plan 0095 D7).

``run_decisions`` keeps its JSONL cases and accuracy maths (``test_harness.py``
pins those numbers), and now also writes an ``eval_runs`` row (``kind =
decisions``), one ``eval_scores`` row per decision-point accuracy, its report
through ``sevn.evals.report`` under ``$SEVN_HOME/evals/reports/`` and ``eval.*``
spans. ``sevn evals run decisions`` is the name; ``sevn evals run <suite>`` (one
decision JSONL file) stays as an alias.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_jev import FakeJev
from support.botcore import arm_configured, secrets_toml, upgrade_home
from support.evals import reports_dir, runs, scores
from support.repo import repo_root
from support.spans import finished, named, one

W2 = pytest.mark.xfail(strict=False, reason="green after W2")
W5 = pytest.mark.xfail(strict=False, reason="green after W5")

_ANSWERS = {"message.intent": ("new_request", 0.9), "message.target_agent": ("none", 0.9)}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from sevn.decisions.jev import use_client

    arm_configured(monkeypatch, tmp_path, secrets_toml("[decisions]\nevals_on = true\n"))
    asyncio.run(upgrade_home(tmp_path))
    use_client(FakeJev(answers=_ANSWERS))
    try:
        yield tmp_path
    finally:
        use_client(None)


def _legacy_report() -> Path:
    day = datetime.now(UTC).date().isoformat()
    return repo_root() / ".ignorelocal" / "evals" / f"{day}.json"


def _cli(*args: str) -> Any:
    from sevn.cli import app
    from typer.testing import CliRunner

    return CliRunner().invoke(app, list(args))


@W5
def test_run_decisions_writes_a_run_row_and_a_shared_report(home: Path) -> None:
    from sevn.evals.decisions import run_decisions

    legacy = _legacy_report()
    existed = legacy.exists()
    outcome = run_decisions()
    assert outcome.disabled is False
    (row,) = runs(home)
    assert outcome.run_id == row["id"]
    assert row["kind"] == "decisions"
    assert row["suite"] == "decisions"
    assert row["bot_id"] is None
    assert row["status"] == "done"
    assert outcome.path == reports_dir(home) / f"{row['id']}.json"
    assert (reports_dir(home) / f"{row['id']}.md").is_file()
    assert legacy.exists() == existed, "reports no longer go under the repo's .ignorelocal/"
    body = json.loads(outcome.path.read_text(encoding="utf-8"))
    delivery = body["delivery"]
    assert delivery["confusion_matrix"] == {
        "queue": {"queue": 4, "steer": 0, "unresolved": 0},
        "steer": {"queue": 4, "steer": 0, "unresolved": 0},
    }
    assert delivery["accuracy"] == delivery["always_queue_accuracy"] == 0.5
    assert set(body["accuracy"]) == {"message.intent", "message.target_agent"}
    assert body["context"]["cases"] >= 6


@W5
def test_decision_accuracies_become_scores(home: Path) -> None:
    from sevn.evals.decisions import run_decisions

    outcome = run_decisions()
    assert outcome.path is not None
    body = json.loads(outcome.path.read_text(encoding="utf-8"))
    stored = {row["evaluator"]: row for row in scores(home, outcome.run_id)}
    for key, value in body["accuracy"].items():
        assert stored[key]["score"] == pytest.approx(value)
        assert stored[key]["turn_id"] is None


@W5
def test_decision_run_is_exported_as_eval_spans(home: Path, span_exporter: Any) -> None:
    from sevn.evals.decisions import run_decisions

    outcome = run_decisions()
    spans = finished(span_exporter)
    run_span = one(spans, "eval.run")
    attrs = dict(run_span.attributes or {})
    assert attrs["sevn.eval.kind"] == "decisions"
    assert attrs["sevn.eval.suite"] == "decisions"
    evaluators = {
        dict(span.attributes or {}).get("sevn.eval.evaluator")
        for span in named(spans, "eval.score")
    }
    assert {row["evaluator"] for row in scores(home, outcome.run_id)} <= evaluators


@W5
def test_cli_run_decisions_writes_a_run(home: Path) -> None:
    result = _cli("evals", "run", "decisions")
    assert result.exit_code == 0, result.output
    (row,) = runs(home)
    assert row["kind"] == "decisions"
    assert (reports_dir(home) / f"{row['id']}.json").is_file()


@W5
def test_cli_old_suite_alias_runs_one_decision_file(home: Path) -> None:
    result = _cli("evals", "run", "steer_vs_queue")
    assert result.exit_code == 0, result.output
    (row,) = runs(home)
    assert row["kind"] == "decisions"
    assert row["suite"] == "steer_vs_queue"
    body = json.loads((reports_dir(home) / f"{row['id']}.json").read_text(encoding="utf-8"))
    matrix = body["delivery"]["confusion_matrix"]
    assert sum(sum(counts.values()) for counts in matrix.values()) > 0


@W2
def test_cli_unknown_suite_is_a_usage_error(home: Path) -> None:
    result = _cli("evals", "run", "no_such_suite")
    assert result.exit_code == 2
    assert "unknown eval suite: no_such_suite" in result.output
    assert runs(home) == []


@W2
def test_cli_decisions_while_off_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_configured(monkeypatch, tmp_path)
    asyncio.run(upgrade_home(tmp_path))
    result = _cli("evals", "run", "decisions")
    assert result.exit_code == 0, result.output
    assert "evals disabled" in result.stdout
    assert runs(tmp_path) == []
    assert not reports_dir(tmp_path).exists()
