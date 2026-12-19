"""Score rows shared by the offline runner and online scoring (plan 0095 D3, D4).

Light on purpose: the turn runner imports online scoring, so nothing here may import
the worker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext
from pydantic_evals.evaluators.evaluator import EvaluatorOutput
from sqlalchemy import select

from sevn.observability.redact import scrub
from sevn.store.models import Event as EventRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from sevn.store.models import Turn as TurnRow

# The ``turn.step`` kinds ``record_action`` gives a tool call. Other steps (a delegate's
# ``subagent`` report) are not tool calls.
_ACTION_KINDS = frozenset({"command", "file.read", "file.saved", "tool"})

CHECK_TIMEOUT_S = 180.0
"""The longest one evaluator may take. Longer than ``judge.JUDGE_TIMEOUT_S``, so a hanging
judge-jev is reported as that."""


@dataclass
class GradedReason(EvaluationReason):
    """A judge's verdict (``value``) together with the number it gave."""

    score: float | None = None


@dataclass
class ErroredReason(EvaluationReason):
    """The evaluator could not judge (a judge-jev operational error): not a pass, not a fail."""


ERRORED = "error"
"""``ErroredReason.value``: a string, so the row stores no verdict and no score."""


@dataclass(frozen=True, slots=True)
class ScoreRow:
    """One evaluator result for one case, as stored in ``eval_scores``."""

    case: str
    evaluator: str
    score: float | None
    passed: bool | None
    reason: str
    turn_id: str | None
    trace_id: str | None
    error: bool = False
    """The evaluator could not judge. Stored as no verdict and no score; counted in ``errors``."""


def trace_id_of(traceparent: str | None) -> str | None:
    """The 32-hex trace id of a W3C ``traceparent``."""
    if traceparent is None:
        return None
    parts = traceparent.split("-")
    if len(parts) != 4 or len(parts[1]) != 32:
        return None
    return parts[1]


def message_text(parts: list[object]) -> str:
    found: list[str] = []
    for part in parts:
        if isinstance(part, Mapping):
            item = cast("Mapping[str, object]", part)
            text = item.get("text")
            if item.get("type") == "text" and isinstance(text, str):
                found.append(text)
    return "".join(found)


async def turn_tool_calls(session: AsyncSession, turn: TurnRow) -> list[str]:
    """Tool names this turn called, in order, as the runtime named them.

    Read from the turn's own ``turn.step`` events, which every runtime records, rather than
    from ``model_messages``: that archive also holds earlier turns' calls. The names are the
    runtime's: sevn's tools on Pydantic AI (``read_file``), the same with a server prefix on
    Claude (``mcp__sevn__read_file``), the CLI's own on Codex or an ACP agent.
    """
    steps = await session.scalars(
        select(EventRow.payload)
        .where(EventRow.type == "turn.step", EventRow.entity == turn.id)
        .order_by(EventRow.seq)
    )
    names: list[str] = []
    for payload in steps:
        name = _step_tool(payload)
        if name is not None:
            names.append(name)
    return names


def _step_tool(payload: Mapping[str, object]) -> str | None:
    if payload.get("kind") not in _ACTION_KINDS:
        return None
    tool = payload.get("tool")
    return tool if isinstance(tool, str) and tool != "" else None


async def bounded_evaluate[I, O, M](
    evaluator: Evaluator[I, O, M], ctx: EvaluatorContext[I, O, M]
) -> EvaluatorOutput:
    """Run one evaluator. Raises ``EvalsError`` when it takes longer than ``CHECK_TIMEOUT_S``.

    A judge that never answers would otherwise hold its run, and online also the scoring
    lock, forever.
    """
    from sevn.evals.errors import EvalsError

    limit = asyncio.timeout(CHECK_TIMEOUT_S)
    try:
        async with limit:
            return await evaluator.evaluate_async(ctx)
    except TimeoutError as exc:
        if limit.expired():
            raise EvalsError(f"no result within {CHECK_TIMEOUT_S:g}s") from exc
        raise


def score_rows(
    name: str, label: str, output: EvaluatorOutput, *, turn_id: str | None, trace_id: str | None
) -> list[ScoreRow]:
    """Store rows for one evaluator's output: one per named result, reasons scrubbed."""
    if isinstance(output, Mapping):
        return [_result(name, key, value, turn_id, trace_id) for key, value in output.items()]
    return [_result(name, label, output, turn_id, trace_id)]


def _result(
    name: str,
    label: str,
    value: EvaluationReason | bool | int | float | str,
    turn_id: str | None,
    trace_id: str | None,
) -> ScoreRow:
    reason = ""
    score: float | None = None
    if isinstance(value, ErroredReason):
        return score_row(name, label, turn_id, trace_id, reason=value.reason or "", error=True)
    if isinstance(value, EvaluationReason):
        score = value.score if isinstance(value, GradedReason) else None
        reason = value.reason or ""
        value = value.value
    if isinstance(value, bool):
        return score_row(name, label, turn_id, trace_id, passed=value, score=score, reason=reason)
    if isinstance(value, int | float):
        return score_row(name, label, turn_id, trace_id, score=float(value), reason=reason)
    return score_row(name, label, turn_id, trace_id, reason=reason or value)


def score_row(
    name: str,
    label: str,
    turn_id: str | None,
    trace_id: str | None,
    *,
    passed: bool | None = None,
    score: float | None = None,
    reason: str = "",
    error: bool = False,
) -> ScoreRow:
    return ScoreRow(
        case=name,
        evaluator=label,
        score=score,
        passed=passed,
        reason=scrub(reason),
        turn_id=turn_id,
        trace_id=trace_id,
        error=error,
    )


def error_row(
    name: str, label: str, exc: Exception, *, turn_id: str | None, trace_id: str | None
) -> ScoreRow:
    """The row of an evaluator that raised: an error, never a failed check.

    The reason names the exception type only, or an ``EvalsError``'s own message, which
    never carries a value.
    """
    from sevn.evals.errors import EvalsError

    detail = exc.message if isinstance(exc, EvalsError) else type(exc).__name__
    return score_row(
        name, label, turn_id, trace_id, reason=f"evaluator error: {detail}", error=True
    )


def summarise(per_case: Sequence[Sequence[ScoreRow]]) -> dict[str, object]:
    """D5 summary: cases, passed, failed, errors, skipped, and the mean of the scored values.

    A case with a failed check is ``failed``. A case with no failed check but an evaluator
    that could not judge is an ``error``. A case where no check gave a result, because each
    was skipped or there is none, is ``skipped``. Every other case ``passed``.
    """
    failed = errors = skipped = 0
    for rows in per_case:
        if any(row.passed is False for row in rows):
            failed += 1
        elif any(row.error for row in rows):
            errors += 1
        elif all(row.passed is None and row.score is None for row in rows):
            skipped += 1
    values: list[float] = []
    for rows in per_case:
        for row in rows:
            if row.passed is not None:
                values.append(1.0 if row.passed else 0.0)
            elif row.score is not None and 0.0 <= row.score <= 1.0:
                values.append(row.score)
    return {
        "cases": len(per_case),
        "passed": len(per_case) - failed - errors - skipped,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "score": sum(values) / len(values) if values else None,
    }


__all__ = [
    "ERRORED",
    "ErroredReason",
    "GradedReason",
    "ScoreRow",
    "bounded_evaluate",
    "error_row",
    "message_text",
    "score_row",
    "score_rows",
    "summarise",
    "trace_id_of",
]
