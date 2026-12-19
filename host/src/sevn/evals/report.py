"""Eval reports and retention (plan 0095 D5).

``write_report`` renders one stored run as ``$SEVN_HOME/evals/reports/<run_id>.json``
and ``.md``. Every reason is scrubbed. ``prune`` drops runs started more than 90 days
ago, with their scores and report files; the host calls it at startup.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from sqlalchemy import delete, literal_column, select

from sevn.domain.session import open_session
from sevn.evals.errors import EvalsError
from sevn.observability.redact import scrub
from sevn.paths import Paths
from sevn.store.models import EvalRun, EvalScore

RETENTION = timedelta(days=90)
DETAILS = "details"
"""Summary key of a decision run's metrics. The JSON report shows them at the top level."""
_SUFFIXES = (".json", ".md")


def reports_root() -> Path:
    return Paths.from_env().home / "evals" / "reports"


async def write_report(run_id: str) -> tuple[Path, Path]:
    """Write the JSON and markdown reports of ``run_id``. Unknown run → ``EvalsError``."""
    async with open_session() as session:
        run = await session.get(EvalRun, run_id)
        if run is None:
            raise EvalsError(f"unknown eval run {run_id}")
        rows = list(
            await session.scalars(
                select(EvalScore)
                .where(EvalScore.run_id == run_id)
                .order_by(literal_column("eval_scores.rowid"))
            )
        )
    body = _body(run, rows)
    folder = reports_root()
    json_path = folder / f"{run.id}.json"
    md_path = folder / f"{run.id}.md"
    await asyncio.to_thread(_write, json_path, json.dumps(body, indent=2) + "\n")
    await asyncio.to_thread(_write, md_path, _markdown(run, rows))
    return json_path, md_path


async def latest_run_id() -> str | None:
    """The most recently started run, or ``None`` when there is none."""
    async with open_session() as session:
        return await session.scalar(
            select(EvalRun.id).order_by(EvalRun.started_at.desc(), EvalRun.id.desc()).limit(1)
        )


async def prune(*, now: datetime | None = None) -> int:
    """Delete runs started more than 90 days before ``now``; return how many went."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current - RETENTION
    async with open_session() as session:
        old = list(await session.scalars(select(EvalRun.id).where(EvalRun.started_at < cutoff)))
        if old:
            await session.execute(delete(EvalScore).where(EvalScore.run_id.in_(old)))
            await session.execute(delete(EvalRun).where(EvalRun.id.in_(old)))
            await session.commit()
    if old:
        await asyncio.to_thread(_remove_reports, reports_root(), old)
    return len(old)


def _body(run: EvalRun, rows: Sequence[EvalScore]) -> dict[str, object]:
    summary = dict(run.summary)
    details = summary.pop(DETAILS, None)
    extra = cast("dict[str, object]", details) if isinstance(details, dict) else {}
    return {
        **extra,
        "run_id": run.id,
        "kind": run.kind,
        "suite": run.suite,
        "bot_id": run.bot_id,
        "runtime": run.runtime,
        "model": run.model,
        "status": run.status,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at is not None else None,
        "summary": summary,
        "scores": [
            {
                "case": row.case,
                "evaluator": row.evaluator,
                "score": row.score,
                "passed": row.passed,
                "reason": scrub(row.reason),
                "turn_id": row.turn_id,
                "trace_id": row.trace_id,
                "cost_usd": row.cost_usd,
            }
            for row in rows
        ],
    }


def _markdown(run: EvalRun, rows: Sequence[EvalScore]) -> str:
    summary = run.summary
    lines = [
        f"# Eval run {run.id}",
        "",
        f"- Suite: {_cell(run.suite)} ({run.kind})",
        f"- Bot: {run.bot_id or '—'}",
        f"- Runtime: {_cell(run.runtime)} · model: {_cell(run.model)}",
        f"- Status: {run.status}",
        f"- Cases: {summary.get('cases', 0)} · passed: {summary.get('passed', '—')}"
        f" · failed: {summary.get('failed', '—')} · errors: {summary.get('errors', 0)}"
        f" · skipped: {summary.get('skipped', 0)}"
        f" · score: {_score(summary.get('score'))}",
        "",
        "| Case | Evaluator | Result | Reason |",
        "|------|-----------|--------|--------|",
    ]
    lines.extend(
        f"| {_cell(row.case)} | {_cell(row.evaluator)} | {_result(row)} "
        f"| {_cell(scrub(row.reason))} |"
        for row in rows
    )
    if not rows:
        lines.append("| — | — | — | no scores |")
    return "\n".join(lines) + "\n"


def _result(row: EvalScore) -> str:
    """The row's result. A skipped check is never stored, so a row with neither a verdict
    nor a score is an evaluator that could not judge."""
    if row.passed is not None:
        return "pass" if row.passed else "fail"
    if row.score is not None:
        return f"{row.score:.2f}"
    return "error"


def _score(value: object) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{value:.2f}"
    return "—"


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").split())


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _remove_reports(folder: Path, run_ids: Sequence[str]) -> None:
    for run_id in run_ids:
        for suffix in _SUFFIXES:
            (folder / f"{run_id}{suffix}").unlink(missing_ok=True)


__all__ = ["DETAILS", "RETENTION", "latest_run_id", "prune", "reports_root", "write_report"]
