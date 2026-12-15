"""Score rows shared by the offline runner and online scoring (plan 0095 D3, D4).

Light on purpose: the turn runner imports online scoring, so nothing here may import
the worker.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from pydantic_evals.evaluators import EvaluationReason
from pydantic_evals.evaluators.evaluator import EvaluatorOutput

from sevn.observability.redact import scrub


@dataclass
class GradedReason(EvaluationReason):
    """A judge's verdict (``value``) together with the number it gave."""

    score: float | None = None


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
) -> ScoreRow:
    return ScoreRow(
        case=name,
        evaluator=label,
        score=score,
        passed=passed,
        reason=scrub(reason),
        turn_id=turn_id,
        trace_id=trace_id,
    )


__all__ = [
    "GradedReason",
    "ScoreRow",
    "message_text",
    "model_tool_calls",
    "score_row",
    "score_rows",
    "trace_id_of",
]
