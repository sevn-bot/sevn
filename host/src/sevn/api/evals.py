"""Read-only eval results (plan 0095 D8)."""

from __future__ import annotations

from sqlalchemy import and_, literal_column, or_, select

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    EvalRunRecord,
    EvalScoreRecord,
    EvalsRunsParams,
    EvalsRunsResult,
    EvalsScoresParams,
    EvalsScoresResult,
)
from sevn.domain.session import open_session
from sevn.protocol.registry import Ctx, method
from sevn.store.models import EvalRun, EvalScore


@method("evals.runs", params=EvalsRunsParams, result=EvalsRunsResult, mutating=False)
async def evals_runs(_ctx: Ctx, params: EvalsRunsParams) -> EvalsRunsResult:
    """Stored runs, newest first. ``before`` a run id gives the page after that run."""
    query = select(EvalRun).order_by(EvalRun.started_at.desc(), EvalRun.id.desc())
    if params.bot_id is not None:
        query = query.where(EvalRun.bot_id == params.bot_id)
    if params.kind is not None:
        query = query.where(EvalRun.kind == params.kind)
    async with open_session() as session:
        if params.before is not None:
            last = await session.get(EvalRun, params.before)
            if last is None:
                raise ProtocolError("not_found", "eval run not found")
            query = query.where(
                or_(
                    EvalRun.started_at < last.started_at,
                    and_(EvalRun.started_at == last.started_at, EvalRun.id < last.id),
                )
            )
        rows = list(await session.scalars(query.limit(params.limit)))
    return EvalsRunsResult(runs=[EvalRunRecord.model_validate(row) for row in rows])


@method("evals.scores", params=EvalsScoresParams, result=EvalsScoresResult, mutating=False)
async def evals_scores(_ctx: Ctx, params: EvalsScoresParams) -> EvalsScoresResult:
    """The scores of one run, in the order they were stored."""
    async with open_session() as session:
        if await session.get(EvalRun, params.run_id) is None:
            raise ProtocolError("not_found", "eval run not found")
        rows = list(
            await session.scalars(
                select(EvalScore)
                .where(EvalScore.run_id == params.run_id)
                .order_by(literal_column("eval_scores.rowid"))
            )
        )
    return EvalsScoresResult(scores=[EvalScoreRecord.model_validate(row) for row in rows])
