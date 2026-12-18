"""Score rows shared by the offline runner and online scoring (plan 0095 D3, D4).

Light on purpose: the turn runner imports online scoring, so nothing here may import
the worker.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pydantic_evals.evaluators import EvaluationReason
from pydantic_evals.evaluators.evaluator import EvaluatorOutput
from sqlalchemy import select

from sevn.observability.redact import scrub
from sevn.store.models import Event as EventRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from sevn.store.models import Turn as TurnRow

# Tool steps a CLI runtime reports, by the kind ``record_action`` gives them.
_STEP_TOOLS = {"command": "shell", "file.read": "file.read", "file.saved": "file.write"}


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


def model_tool_calls(messages: list[object] | None) -> list[str] | None:
    """Tool names from Pydantic AI history, or ``None`` when the runtime keeps none."""
    if not messages:
        return None
    names: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        item = cast("Mapping[str, object]", message)
        parts = item.get("parts")
        if item.get("kind") != "response" or not isinstance(parts, list):
            continue
        for part in cast("list[object]", parts):
            if isinstance(part, Mapping):
                call = cast("Mapping[str, object]", part)
                name = call.get("tool_name")
                if call.get("part_kind") == "tool-call" and isinstance(name, str):
                    names.append(name)
    return names


async def turn_tool_calls(session: AsyncSession, turn: TurnRow) -> list[str]:
    """Tool names a turn called: from its Pydantic AI history, else from its ``turn.step`` events.

    CLI runtimes keep no model history; they record each tool action as a step instead.
    """
    tools = model_tool_calls(turn.model_messages)
    if tools is not None:
        return tools
    steps = await session.scalars(
        select(EventRow.payload)
        .where(EventRow.type == "turn.step", EventRow.entity == turn.id)
        .order_by(EventRow.seq)
    )
    return [_step_tool(payload) for payload in steps]


def _step_tool(payload: Mapping[str, object]) -> str:
    kind = payload.get("kind")
    if isinstance(kind, str) and kind in _STEP_TOOLS:
        return _STEP_TOOLS[kind]
    name = payload.get("name")
    return name if isinstance(name, str) else "tool"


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
    """D5 summary: cases, passed, failed, errors, and the mean of the scored values.

    A case with a failed check is ``failed``. A case with no failed check but an evaluator
    that could not judge is an ``error``. Every other case ``passed``.
    """
    failed = sum(1 for rows in per_case if any(row.passed is False for row in rows))
    errors = sum(
        1
        for rows in per_case
        if not any(row.passed is False for row in rows) and any(row.error for row in rows)
    )
    values: list[float] = []
    for rows in per_case:
        for row in rows:
            if row.passed is not None:
                values.append(1.0 if row.passed else 0.0)
            elif row.score is not None and 0.0 <= row.score <= 1.0:
                values.append(row.score)
    return {
        "cases": len(per_case),
        "passed": len(per_case) - failed - errors,
        "failed": failed,
        "errors": errors,
        "score": sum(values) / len(values) if values else None,
    }


__all__ = [
    "ERRORED",
    "ErroredReason",
    "GradedReason",
    "ScoreRow",
    "error_row",
    "message_text",
    "model_tool_calls",
    "score_row",
    "score_rows",
    "summarise",
    "trace_id_of",
]
