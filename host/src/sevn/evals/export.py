"""Eval runs as spans, and eval scores sent to Datadog (plan 0095 D6).

With a tracer provider installed, a finished run is an ``eval.run`` span with one
``eval.score`` child per score. A score of a turn links to the span context stored in
``jobs.trace_parent``, so it can be followed to the message's trace. Logfire and any
OTLP backend receive these spans through the host's own exporter.

With a Datadog preset, the scores also go to its evaluations intake. There they join the
turn's agent-run span, because LLM Observability holds only the GenAI spans of a trace.
Export never raises: a failure is logged once and dropped.

A reason can quote the message, so it is exported like message text: size and hash only,
unless ``observability.capture_content`` is on.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import httpx
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Link, SpanContext
from sqlalchemy import literal_column, select

from sevn import __version__
from sevn.config import SECRET_REF_PREFIX, ObservabilitySettings, Settings
from sevn.domain.session import open_session
from sevn.evals.errors import EvalsError
from sevn.log import logger
from sevn.observability.presets import DATADOG_KEY_HEADER, DATADOG_KEY_REF
from sevn.observability.redact import content_attributes, scrub
from sevn.observability.spans import (
    BOT_ID,
    MODEL,
    RUNTIME,
    SCOPE,
    TURN_ID,
    agent_traceparent,
    parent_context,
    traceparent,
    tracing_on,
)
from sevn.paths import Paths
from sevn.secrets.backends import open_backend
from sevn.secrets.errors import SecretNotFound
from sevn.store.models import EvalRun, EvalScore
from sevn.store.models import Job as JobRow
from sevn.store.models import Turn as TurnRow

RUN = "eval.run"
SCORE = "eval.score"
KIND = "sevn.eval.kind"
SUITE = "sevn.eval.suite"
EVALUATOR = "sevn.eval.evaluator"
SCORE_VALUE = "sevn.eval.score"
PASSED = "sevn.eval.passed"
REASON = "sevn.eval.reason"

_DATADOG_PRESETS = frozenset({"datadog-agent", "datadog-agentless"})
_LABEL_MAX = 100
_LABEL_UNSAFE = re.compile(r"[^A-Za-z0-9_]")
_TIMEOUT_S = 5.0

_transport: httpx.AsyncBaseTransport | None = None
_no_key_noted = False


class _SendError(EvalsError):
    """The scores were not sent. The message never holds the key or the body."""


class _NoKeyError(EvalsError):
    """No Datadog API key is stored. A normal setup with a Datadog Agent."""


def use_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Send the intake request through ``transport``. ``None`` restores the network."""
    global _transport
    _transport = transport


async def export_run(run_id: str) -> None:
    """Export a finished run. Never raises; one attempt, bounded by ``_TIMEOUT_S``."""
    try:
        await _export(run_id)
    except _NoKeyError:
        _note_no_key()
    except _SendError as exc:
        logger.warning("eval scores were not sent to Datadog ({reason})", reason=str(exc))
    except Exception as exc:  # noqa: BLE001 — export must never fail a run or a turn
        logger.warning("eval export failed ({kind})", kind=type(exc).__name__)


def _note_no_key() -> None:
    """Say so once per process, not once per run."""
    global _no_key_noted
    if not _no_key_noted:
        _no_key_noted = True
        logger.info("eval scores are not sent to Datadog: no API key is set")


async def _export(run_id: str) -> None:
    settings = Settings.load()
    if not tracing_on() and not _datadog_on(settings.observability):
        return
    async with open_session() as session:
        run = await session.get(EvalRun, run_id)
        if run is None:
            return
        rows = list(
            await session.scalars(
                select(EvalScore)
                .where(EvalScore.run_id == run_id)
                .order_by(literal_column("eval_scores.rowid"))
            )
        )
        turns = await session.execute(
            select(TurnRow.id, TurnRow.job_ids).where(
                TurnRow.id.in_({row.turn_id for row in rows if row.turn_id is not None})
            )
        )
        jobs = {turn_id: job_ids[0] for turn_id, job_ids in turns if job_ids}
        found = await session.execute(
            select(JobRow.id, JobRow.trace_parent).where(JobRow.id.in_(set(jobs.values())))
        )
        parents = {job_id: parent for job_id, parent in found}
    scored = [
        None if row.turn_id is None else parents.get(jobs.get(row.turn_id, "")) for row in rows
    ]
    obs = settings.observability
    own = _emit_spans(run, rows, scored, capture=obs.capture_content)
    if not _datadog_on(obs):
        return
    # Without an agent-run span (a CLI runtime, or a turn of another process) the metric
    # joins the job span. A score with no turn (a decision accuracy) joins its own span.
    joins = [
        (agent_traceparent(row.turn_id) if row.turn_id is not None else None) or parent or mine
        for row, parent, mine in zip(rows, scored, own, strict=True)
    ]
    metrics = _metrics(run, rows, joins, ml_app=obs.service_name, capture=obs.capture_content)
    if metrics:
        await _send(settings, metrics)


# --- spans ----------------------------------------------------------------------------


def _emit_spans(
    run: EvalRun, rows: Sequence[EvalScore], parents: Sequence[str | None], *, capture: bool
) -> list[str | None]:
    """Emit the run and its scores; return each score span's own ``traceparent``."""
    tracer = trace.get_tracer(SCOPE, __version__)
    start = _nanoseconds(run.started_at)
    end = _nanoseconds(run.finished_at or run.started_at)
    attributes: dict[str, str] = {
        KIND: run.kind,
        SUITE: scrub(run.suite),
        RUNTIME: run.runtime,
        MODEL: run.model,
    }
    if run.bot_id is not None:
        attributes[BOT_ID] = run.bot_id
    run_span = tracer.start_span(RUN, context=Context(), attributes=attributes, start_time=start)
    inside = trace.set_span_in_context(run_span, Context())
    own: list[str | None] = []
    for row, parent in zip(rows, parents, strict=True):
        context = _span_context(parent)
        span = tracer.start_span(
            SCORE,
            context=inside,
            attributes=_score_attributes(row, capture=capture),
            links=[] if context is None else [Link(context)],
            start_time=end,
        )
        own.append(traceparent(span))
        span.end(end_time=end)
    run_span.end(end_time=end)
    return own


def _score_attributes(row: EvalScore, *, capture: bool) -> dict[str, str | float | bool]:
    attributes: dict[str, str | float | bool] = {EVALUATOR: row.evaluator}
    if row.reason and capture:
        attributes[REASON] = scrub(row.reason)
    elif row.reason:
        attributes.update(content_attributes(row.reason, capture=False))
    if row.score is not None:
        attributes[SCORE_VALUE] = row.score
    if row.passed is not None:
        attributes[PASSED] = row.passed
    if row.turn_id is not None:
        attributes[TURN_ID] = row.turn_id
    return attributes


def _span_context(value: str | None) -> SpanContext | None:
    context = trace.get_current_span(parent_context(value)).get_span_context()
    return context if context.is_valid else None


def _nanoseconds(when: datetime) -> int:
    """Epoch nanoseconds. SQLite returns naive values, which are UTC."""
    aware = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
    return int(aware.timestamp() * 1_000_000) * 1_000


# --- Datadog evaluations intake ---------------------------------------------------------


def eval_metric(
    *,
    traceparent: str,
    evaluator: str,
    score: float | None,
    passed: bool | None,
    reason: str | None,
    kind: str,
    suite: str,
    ml_app: str,
    timestamp_ms: int,
) -> dict[str, object]:
    """One metric of Datadog's v2 eval-metric intake, joined to the span in ``traceparent``.

    ``reason`` is sent scrubbed. ``None`` or an empty string sends no reasoning.
    """
    context = _span_context(traceparent)
    if context is None:
        raise ValueError("an eval metric needs a valid traceparent")
    metric: dict[str, object] = {
        "join_on": {
            "span": {
                "span_id": _datadog_id(context.span_id),
                "trace_id": _datadog_id(context.trace_id),
            },
        },
        "ml_app": ml_app,
        "timestamp_ms": timestamp_ms,
        "label": _label(evaluator),
        "tags": ["source:otel", f"{KIND}:{kind}", f"{SUITE}:{scrub(suite)}"],
    }
    if score is not None:
        metric["metric_type"] = "score"
        metric["score_value"] = score
    elif passed is not None:
        metric["metric_type"] = "boolean"
        metric["boolean_value"] = passed
    else:
        raise ValueError("an eval metric needs a score or a verdict")
    if reason:
        metric["reasoning"] = scrub(reason)
    if passed is not None:
        metric["assessment"] = "pass" if passed else "fail"
    return metric


def datadog_body(metrics: Sequence[Mapping[str, object]]) -> dict[str, object]:
    return {
        "data": {"type": "evaluation_metric", "attributes": {"metrics": list(metrics)}},
    }


def _datadog_id(value: int) -> str:
    """An OTel trace or span id as this intake takes it: a decimal string."""
    return str(value)


def _label(evaluator: str) -> str:
    """``evaluator`` as ``[A-Za-z][A-Za-z0-9_]*``, at most 100 characters."""
    label = _LABEL_UNSAFE.sub("_", evaluator)
    if not label[:1].isalpha():
        label = f"eval_{label}"
    return label[:_LABEL_MAX]


def _metrics(
    run: EvalRun,
    rows: Sequence[EvalScore],
    joins: Sequence[str | None],
    *,
    ml_app: str,
    capture: bool,
) -> list[dict[str, object]]:
    timestamp_ms = _nanoseconds(run.finished_at or run.started_at) // 1_000_000
    return [
        eval_metric(
            traceparent=join,
            evaluator=row.evaluator,
            score=row.score,
            passed=row.passed,
            reason=row.reason if capture else None,
            kind=run.kind,
            suite=run.suite,
            ml_app=ml_app,
            timestamp_ms=timestamp_ms,
        )
        for row, join in zip(rows, joins, strict=True)
        if join is not None and (row.score is not None or row.passed is not None)
    ]


def _datadog_on(obs: ObservabilitySettings) -> bool:
    """A Datadog preset, unless the exporter is off or sends somewhere else."""
    return obs.preset in _DATADOG_PRESETS and obs.exporter not in ("none", "logfire")


def _api_key(settings: Settings) -> str:
    ref = settings.observability.headers.get(DATADOG_KEY_HEADER, DATADOG_KEY_REF)
    try:
        return open_backend(settings, Paths.from_env()).get(ref.removeprefix(SECRET_REF_PREFIX))
    except SecretNotFound:
        raise _NoKeyError("no Datadog API key is stored") from None


async def _send(settings: Settings, metrics: Sequence[Mapping[str, object]]) -> None:
    key = await asyncio.to_thread(_api_key, settings)
    url = f"https://api.{settings.observability.datadog_site}/api/intake/llm-obs/v2/eval-metric"
    async with httpx.AsyncClient(transport=_transport, timeout=_TIMEOUT_S) as client:
        response = await client.post(url, json=datadog_body(metrics), headers={"DD-API-KEY": key})
    if not response.is_success:
        raise _SendError(f"HTTP {response.status_code}")


__all__ = ["datadog_body", "eval_metric", "export_run", "use_transport"]
