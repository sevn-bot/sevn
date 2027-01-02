"""Agent evaluators (plan 0095 D2).

Every evaluator reads an ``AgentOutcome``: the reply text, the tool names called, the
case workspace, the duration and the cost. A pass or fail is an ``EvaluationReason``
whose reason says why it failed. A skipped evaluation is an empty mapping: an unknown
cost, file checks without a workspace, and ``JevJudge`` without ``judge-jev``. A judge
that could not judge (``judge-jev`` with no verdict) returns an ``ErroredReason``: neither
a pass nor a fail, counted as an error.

Judges see only scrubbed text (``observability.redact.scrub``), and their reasons are
scrubbed before they are returned.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pydantic_ai.models import Model
from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext
from pydantic_evals.evaluators.evaluator import EvaluatorOutput
from pydantic_evals.evaluators.llm_as_a_judge import judge_input_output

from sevn.config import Settings
from sevn.evals.errors import EvalsError
from sevn.evals.judge import run_judge_jev
from sevn.evals.scoring import ERRORED, ErroredReason, GradedReason
from sevn.observability.redact import scrub
from sevn.runtime.models import cheapest_configured_model, resolve_model

type Context = EvaluatorContext[object, object, object]

_judge_override: Model | None = None


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    """What one agent case produced: the output every evaluator reads."""

    text: str
    tool_calls: list[str]
    workspace: Path | None
    duration_s: float
    cost_usd: float | None


def use_judge_model(model: Model | None) -> None:
    """Install ``model`` for every ``LLMJudge``. ``None`` clears it. Tests script a fake."""
    global _judge_override
    _judge_override = model


def _outcome(ctx: Context) -> AgentOutcome:
    output = ctx.output
    if isinstance(output, AgentOutcome):
        return output
    text = "" if output is None else str(output)
    return AgentOutcome(
        text=text, tool_calls=[], workspace=None, duration_s=ctx.duration, cost_usd=None
    )


def _request_text(inputs: object) -> str:
    if isinstance(inputs, str):
        return inputs
    if isinstance(inputs, Mapping):
        text = cast("Mapping[str, object]", inputs).get("text")
        return text if isinstance(text, str) else ""
    text = getattr(inputs, "text", "")
    return text if isinstance(text, str) else ""


def _skipped() -> EvaluatorOutput:
    """A skipped evaluation: no result, so it is neither a pass nor a fail."""
    return {}


def _verdict(passed: bool, failure: str) -> EvaluationReason:
    return EvaluationReason(value=passed, reason=None if passed else failure)


def _require_text(name: str, value: object) -> str:
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"{name} must be a number >= 0")
    return float(value)


def _require_count(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer >= 0")
    return value


def _inside(workspace: Path, relative: str) -> Path | None:
    """``relative`` resolved inside ``workspace``, or ``None`` when it leaves it."""
    root = workspace.resolve()
    candidate = (root / relative).resolve()
    return candidate if candidate.is_relative_to(root) else None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    except OSError:
        return None


# --- deterministic ------------------------------------------------------------------


@dataclass(repr=False)
class Contains(Evaluator[object, object, object]):
    """The reply text contains ``value``."""

    value: str

    def __post_init__(self) -> None:
        _require_text("Contains.value", self.value)

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        found = self.value in _outcome(ctx).text
        return _verdict(found, f"the reply does not contain {self.value!r}")


@dataclass(repr=False)
class Regex(Evaluator[object, object, object]):
    """The reply text matches ``pattern`` (``re.search``)."""

    pattern: str

    def __post_init__(self) -> None:
        try:
            re.compile(_require_text("Regex.pattern", self.pattern))
        except re.error as exc:
            raise ValueError("Regex.pattern is not a valid regular expression") from exc

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        found = re.search(self.pattern, _outcome(ctx).text) is not None
        return _verdict(found, f"the reply does not match {self.pattern!r}")


@dataclass(repr=False)
class FileExists(Evaluator[object, object, object]):
    """``path`` (relative to the case workspace) is a file."""

    path: str

    def __post_init__(self) -> None:
        _require_text("FileExists.path", self.path)

    async def evaluate(self, ctx: Context) -> EvaluatorOutput:
        workspace = _outcome(ctx).workspace
        if workspace is None:
            return _skipped()
        target = await asyncio.to_thread(_inside, workspace, self.path)
        if target is None:
            return _verdict(False, f"{self.path} is outside the workspace")
        exists = await asyncio.to_thread(target.is_file)
        return _verdict(exists, f"{self.path} does not exist")


@dataclass(repr=False)
class FileContains(Evaluator[object, object, object]):
    """The file at ``path`` (relative to the case workspace) contains ``value``."""

    path: str
    value: str

    def __post_init__(self) -> None:
        _require_text("FileContains.path", self.path)
        _require_text("FileContains.value", self.value)

    async def evaluate(self, ctx: Context) -> EvaluatorOutput:
        workspace = _outcome(ctx).workspace
        if workspace is None:
            return _skipped()
        target = await asyncio.to_thread(_inside, workspace, self.path)
        if target is None:
            return _verdict(False, f"{self.path} is outside the workspace")
        text = await asyncio.to_thread(_read_text, target)
        if text is None:
            return _verdict(False, f"{self.path} does not exist")
        return _verdict(self.value in text, f"{self.path} does not contain {self.value!r}")


@dataclass(repr=False)
class ToolCalled(Evaluator[object, object, object]):
    """The tool ``name`` was called between ``min`` and ``max`` times (``max=None``: no cap)."""

    name: str
    min: int = 1
    max: int | None = None

    def __post_init__(self) -> None:
        _require_text("ToolCalled.name", self.name)
        _require_count("ToolCalled.min", self.min)
        if self.max is not None and _require_count("ToolCalled.max", self.max) < self.min:
            raise ValueError("ToolCalled.max must be >= min")

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        count = _outcome(ctx).tool_calls.count(self.name)
        passed = count >= self.min and (self.max is None or count <= self.max)
        bounds = f"at least {self.min}" if self.max is None else f"{self.min} to {self.max}"
        return _verdict(passed, f"{self.name} was called {count} times, expected {bounds}")


@dataclass(repr=False)
class NoToolCalled(Evaluator[object, object, object]):
    """The tool ``name`` was never called; with ``name=None``, no tool was called at all."""

    name: str | None = None

    def __post_init__(self) -> None:
        if self.name is not None:
            _require_text("NoToolCalled.name", self.name)

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        calls = _outcome(ctx).tool_calls
        if self.name is None:
            return _verdict(not calls, f"tools were called: {', '.join(sorted(set(calls)))}")
        return _verdict(self.name not in calls, f"{self.name} was called")


@dataclass(repr=False)
class FinishedWithin(Evaluator[object, object, object]):
    """The case finished in at most ``seconds``."""

    seconds: float

    def __post_init__(self) -> None:
        _require_number("FinishedWithin.seconds", self.seconds)

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        duration = _outcome(ctx).duration_s
        return _verdict(
            duration <= self.seconds, f"took {duration:.1f}s, more than {self.seconds:g}s"
        )


@dataclass(repr=False)
class CostBelow(Evaluator[object, object, object]):
    """The case cost less than ``usd``. Skipped when the cost is unknown."""

    usd: float

    def __post_init__(self) -> None:
        _require_number("CostBelow.usd", self.usd)

    def evaluate(self, ctx: Context) -> EvaluatorOutput:
        cost = _outcome(ctx).cost_usd
        if cost is None:
            return _skipped()
        return _verdict(cost < self.usd, f"cost ${cost:.4f}, not below ${self.usd:g}")


# --- judges ---------------------------------------------------------------------------


async def _judge_model(name: str | None) -> Model:
    """The ``use_judge_model`` override, else the model ``_resolve_judge`` picks."""
    if _judge_override is not None:
        return _judge_override
    return await asyncio.to_thread(_resolve_judge, name)


def _resolve_judge(name: str | None) -> Model:
    """``name``, else ``evals.judge_model``, else the cheapest configured model.

    Provider keys come from the secret backend, so this runs off the event loop.
    """
    chosen = name or Settings.load().evals.judge_model or cheapest_configured_model()
    if chosen is None:
        raise EvalsError("no judge model is configured")
    return resolve_model(chosen)


@dataclass(repr=False)
class LLMJudge(Evaluator[object, object, object]):
    """An LLM grades the reply against ``rubric``. It sees the request, reply and rubric."""

    rubric: str
    model: str | None = None

    def __post_init__(self) -> None:
        _require_text("LLMJudge.rubric", self.rubric)
        if self.model is not None:
            _require_text("LLMJudge.model", self.model)

    async def evaluate(self, ctx: Context) -> EvaluatorOutput:
        grading = await judge_input_output(
            scrub(_request_text(ctx.inputs)),
            scrub(_outcome(ctx).text),
            scrub(self.rubric),
            await _judge_model(self.model),
        )
        return GradedReason(value=grading.pass_, reason=scrub(grading.reason), score=grading.score)


@dataclass(repr=False)
class JevJudge(Evaluator[object, object, object]):
    """judge-jev grades the reply against ``rubric``. Skipped when judge-jev is missing."""

    rubric: str

    def __post_init__(self) -> None:
        _require_text("JevJudge.rubric", self.rubric)

    async def evaluate(self, ctx: Context) -> EvaluatorOutput:
        result = await run_judge_jev(
            scrub(self.rubric),
            scrub(_outcome(ctx).text),
            {"request": scrub(_request_text(ctx.inputs))},
        )
        if result.status == "skipped" or result.verdict == "skip":
            return _skipped()
        if result.status == "error":
            return ErroredReason(value=ERRORED, reason=f"judge-jev error: {result.reason}")
        if result.verdict == "pass":
            return EvaluationReason(value=True, reason="judge-jev: pass")
        if result.verdict == "fail":
            return EvaluationReason(value=False, reason="judge-jev: fail")
        return EvaluationReason(value=False, reason=f"judge-jev: {result.verdict}")


EVALUATORS: tuple[type[Evaluator[object, object, object]], ...] = (
    Contains,
    Regex,
    FileExists,
    FileContains,
    ToolCalled,
    NoToolCalled,
    FinishedWithin,
    CostBelow,
    LLMJudge,
    JevJudge,
)

__all__ = [
    "EVALUATORS",
    "AgentOutcome",
    "Contains",
    "CostBelow",
    "FileContains",
    "FileExists",
    "FinishedWithin",
    "JevJudge",
    "LLMJudge",
    "NoToolCalled",
    "Regex",
    "ToolCalled",
    "use_judge_model",
]
