"""``sevn evals``: run, list and report agent, decision and retrieval evals (plan 0095 D8).

Mounted on the main CLI as ``evals``. Nothing runs unless ``decisions.evals_on`` is set.
"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

import typer

from sevn.config import Settings
from sevn.http import start_observability
from sevn.paths import Paths
from sevn.store.db import upgrade

if TYPE_CHECKING:
    from sevn.evals.agents import RunResult
    from sevn.evals.datasets import AgentDataset
    from sevn.evals.retrieval import RetrievalOutcome

evals_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)


@evals_app.command("run")
def evals_run(
    suite: str,
    bot: Annotated[str | None, typer.Option("--bot", help="Bot the agent cases run on.")] = None,
    skill: Annotated[
        str | None, typer.Option("--skill", help="Only this skill's datasets.")
    ] = None,
    name: Annotated[str | None, typer.Option("--suite", help="Only the dataset named so.")] = None,
    runtime: Annotated[str | None, typer.Option("--runtime")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    concurrency: Annotated[int, typer.Option("--concurrency", min=1, max=4)] = 2,
    keep: Annotated[bool, typer.Option("--keep", help="Keep the case workspaces.")] = False,
) -> None:
    """Run ``agents`` datasets on a bot, score ``retrieval``, or replay ``decisions`` or one file.

    Nothing runs unless ``decisions.evals_on`` is set. ``agents`` exits 1 when a case
    fails, and 2 when no case failed but an evaluator could not judge or a case had every
    check skipped. ``retrieval`` calls no model and exits 1 when its safety gate fails.
    """
    if suite == "agents":
        _evals_run_agents(
            bot=bot,
            skill=skill,
            name=name,
            runtime=runtime,
            model=model,
            concurrency=concurrency,
            keep=keep,
        )
        return
    if suite == "retrieval":
        _evals_run_retrieval()
        return
    from sevn.evals.decisions import decision_suites, run_decisions
    from sevn.evals.errors import EvalsError

    if suite != "decisions" and suite not in decision_suites():
        typer.echo(f"unknown eval suite: {suite}", err=True)
        raise typer.Exit(code=2)
    settings = Settings.load()
    if not settings.decisions.evals_on:
        typer.echo("evals disabled")
        return
    try:
        with _telemetry(settings):
            outcome = run_decisions(suite)
    except EvalsError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"report: {outcome.path}")


def _evals_run_retrieval() -> None:
    from sevn.evals.errors import EvalsError
    from sevn.evals.retrieval import discover_retrieval, load_retrieval_dataset, run_retrieval

    settings = Settings.load()
    if not settings.decisions.evals_on:
        typer.echo("evals disabled")
        return
    refs = discover_retrieval()
    if not refs:
        typer.echo("no retrieval eval datasets found", err=True)
        raise typer.Exit(code=2)
    try:
        datasets = [load_retrieval_dataset(ref.path) for ref in refs]
        with _telemetry(settings):
            outcome = run_retrieval(datasets)
    except EvalsError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=2) from exc
    _print_retrieval(outcome)
    if outcome.gates["safety"]["status"] == "fail":
        raise typer.Exit(code=1)


def _print_retrieval(outcome: RetrievalOutcome) -> None:
    from sevn.evals.retrieval import (
        LEGACY_NDCG,
        LEGACY_RECALL,
        RANKED_NDCG,
        RANKED_RECALL,
        TURN_HIT,
    )

    columns = (RANKED_RECALL, RANKED_NDCG, LEGACY_RECALL, LEGACY_NDCG, TURN_HIT)
    titles = [column.replace("/", " ") for column in columns]
    typer.echo(f"{'class':<16}" + "  ".join(titles))
    for name, scores in outcome.table.items():
        cells = (f"{scores[column]:.2f}" if column in scores else "-" for column in columns)
        typer.echo(
            f"{name:<16}"
            + "  ".join(f"{cell:>{len(title)}}" for cell, title in zip(cells, titles, strict=True))
        )
    for name, gate in outcome.gates.items():
        facts = ", ".join(f"{key} {_fact(value)}" for key, value in gate.items() if key != "status")
        typer.echo(f"{name}: {gate['status']} ({facts})")
    typer.echo(f"report: {outcome.path}")


def _fact(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, list):
        return " ".join(map(str, cast("list[object]", value))) or "none"
    return "-" if value is None else str(value)


@contextmanager
def _telemetry(settings: Settings) -> Generator[None]:
    """Export this process's spans as the host would, and flush them on exit."""
    handle = start_observability(settings)
    try:
        yield
    finally:
        handle.shutdown()


def _evals_run_agents(
    *,
    bot: str | None,
    skill: str | None,
    name: str | None,
    runtime: str | None,
    model: str | None,
    concurrency: int,
    keep: bool,
) -> None:
    from sevn.evals.datasets import discover, load_dataset
    from sevn.evals.errors import EvalsError

    settings = Settings.load()
    if not settings.decisions.evals_on:
        typer.echo("evals disabled")
        return
    if bot is None:
        typer.echo("--bot is required to run agent evals", err=True)
        raise typer.Exit(code=2)
    refs = discover(skill=skill) if skill is not None else discover(bot_id=bot)
    if name is not None:
        refs = [ref for ref in refs if ref.name == name]
        if not refs:
            typer.echo(f"unknown suite: {name}", err=True)
            raise typer.Exit(code=2)
    if not refs:
        typer.echo("no agent eval datasets found", err=True)
        raise typer.Exit(code=2)
    try:
        datasets: list[AgentDataset] = [load_dataset(ref.path) for ref in refs]
        with _telemetry(settings):
            results = asyncio.run(
                _run_agent_suites(datasets, bot, runtime, model, concurrency=concurrency, keep=keep)
            )
    except EvalsError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=2) from exc
    for result in results:
        _print_agent_run(result)
    if any(result.failed for result in results):
        raise typer.Exit(code=1)
    if any(result.errors or result.skipped for result in results):
        # No check failed, but a case has no verdict: an evaluator could not judge it, or
        # every check was skipped. The run proves nothing about that case.
        raise typer.Exit(code=2)


async def _run_agent_suites(
    datasets: list[AgentDataset],
    bot: str,
    runtime: str | None,
    model: str | None,
    *,
    concurrency: int,
    keep: bool,
) -> list[RunResult]:
    from sevn.evals.agents import local_worker, run

    results: list[RunResult] = []
    async with local_worker():
        for dataset in datasets:
            results.append(
                await run(
                    dataset, bot, runtime=runtime, model=model, concurrency=concurrency, keep=keep
                )
            )
    return results


def _print_agent_run(result: RunResult) -> None:
    summary = result.summary
    score = summary.get("score")
    shown = f"{score:.2f}" if isinstance(score, float) else "-"
    skipped = f", {result.skipped} skipped" if result.skipped else ""
    typer.echo(
        f"{result.suite}: {summary.get('passed')}/{summary.get('cases')} cases passed{skipped}, "
        f"score {shown} (run {result.run_id})"
    )
    for row in result.scores:
        if row.error:
            verdict = "ERROR"
        elif row.passed is not None:
            verdict = "pass" if row.passed else "FAIL"
        else:
            verdict = f"{row.score:.2f}" if row.score is not None else "-"
        reason = f"  {row.reason}" if row.reason and row.passed is not True else ""
        typer.echo(f"  {row.case:<28} {row.evaluator:<16} {verdict}{reason}")
    typer.echo(f"report: {result.report[1]}")


@evals_app.command("list")
def evals_list(
    bot: Annotated[str | None, typer.Option("--bot")] = None,
    skill: Annotated[str | None, typer.Option("--skill")] = None,
) -> None:
    """List agent and retrieval eval datasets and where each comes from."""
    from sevn.evals.datasets import discover
    from sevn.evals.retrieval_data import discover_retrieval

    for ref in discover(bot_id=bot, skill=skill):
        label = "bundled" if ref.source == "bundled" else f"{ref.source}:{ref.owner}"
        typer.echo(f"{ref.name}\t{label}\t{ref.path}")
    if bot is None and skill is None:
        # A retrieval dataset belongs to no bot and no skill.
        for ref in discover_retrieval():
            typer.echo(f"{ref.path.stem}\tretrieval:{ref.source}\t{ref.path}")


@evals_app.command("report")
def evals_report(run_id: Annotated[str | None, typer.Argument()] = None) -> None:
    """Print the report of one eval run, or of the latest run."""
    from sevn.evals.errors import EvalsError

    try:
        path = asyncio.run(_eval_report(run_id))
    except EvalsError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(path.read_text(encoding="utf-8"), nl=False)


async def _eval_report(run_id: str | None) -> Path:
    from sevn.evals.errors import EvalsError
    from sevn.evals.report import latest_run_id, write_report

    await upgrade(f"sqlite+aiosqlite:///{Paths.from_env().db}")
    chosen = run_id if run_id is not None else await latest_run_id()
    if chosen is None:
        raise EvalsError("no eval runs yet")
    _json_path, markdown = await write_report(chosen)
    return markdown


__all__ = ["evals_app"]
