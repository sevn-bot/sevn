"""Eval spans and the Datadog evaluations intake (plan 0095 D6; K-CANARY).

Contract under test: ``sevn.evals.export`` — ``eval.run`` / ``eval.score`` spans
linked to the scored turn's trace, ``eval_metric`` / ``datadog_body`` (the W0.2
eval-metric payload) and ``use_transport`` (an ``httpx`` transport override, so the
intake is a fake here). Spans go to the in-memory exporter; nothing leaves the host.

(The plan names this file ``test_export.py``; ``host/tests/contracts/test_export.py``
already owns that basename, and the tests tree has no packages.)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.evals import (
    agent_model,
    clear_fakes,
    create_bot,
    drain_online,
    evals_host,
    evals_toml,
    fake_key,
    finished_turn,
    insert_run,
    insert_score,
    install_agent,
    judge_model,
    reports_dir,
    runs,
    scores,
    write_dataset,
)
from support.observability import loguru_warnings, store_secret
from support.spans import finished, in_memory_spans, named, one, trace_hex, with_attribute

_ALL = "sample_ratio = 1.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
_TRACE_DEC = str(int("0af7651916cd43dd8448eb211c80319c", 16))
_SPAN_DEC = str(int("b7ad6b7169203331", 16))
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_INTAKE = "https://api.datadoghq.eu/api/intake/llm-obs/v2/eval-metric"
_DATADOG = '[observability]\npreset = "datadog-agentless"\ndatadog_site = "datadoghq.eu"\n'
_CAPTURE = "capture_content = true\n"
_NO_KEY = "eval scores are not sent to Datadog: no API key is set"


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from sevn.evals import export

    # Once per process in the product, so each test starts unnoted.
    monkeypatch.setattr(export, "_no_key_noted", False)
    try:
        yield
    finally:
        clear_fakes()


class Intake:
    """A fake Datadog intake behind ``httpx.MockTransport``."""

    def __init__(self, status: int = 202, error: Exception | None = None) -> None:
        self.requests: list[Any] = []
        self.status = status
        self.error = error

    def transport(self) -> Any:
        import httpx

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if self.error is not None:
                raise self.error
            return httpx.Response(self.status, json={})

        return httpx.MockTransport(handle)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(item.content.decode("utf-8")) for item in self.requests]

    def text(self) -> str:
        return "\n".join(item.content.decode("utf-8") for item in self.requests)


def _install(intake: Intake | None = None, **judge: Any) -> None:
    from sevn.evals.evaluators import use_judge_model
    from sevn.evals.export import use_transport

    use_judge_model(judge_model(**judge))
    if intake is not None:
        use_transport(intake.transport())


async def _scored_turn(home: Path, client: Any, text: str = "summarise the notes") -> Any:
    bot = await create_bot(client)
    turn = await finished_turn(home, client, bot["id"], text)
    await drain_online()
    return bot, turn


def _agent_span(spans: list[Any], turn_span: Any) -> Any:
    """The GenAI agent-run span directly under ``turn_span``."""
    (found,) = [
        span
        for span in with_attribute(spans, "gen_ai.operation.name", "invoke_agent")
        if span.parent is not None and span.parent.span_id == turn_span.context.span_id
    ]
    return found


def _decimal_ids(span: Any) -> dict[str, str]:
    return {"span_id": str(span.context.span_id), "trace_id": str(span.context.trace_id)}


def _metrics(intake: Intake) -> list[dict[str, Any]]:
    (body,) = intake.bodies()
    found: list[dict[str, Any]] = body["data"]["attributes"]["metrics"]
    return found


# --- the eval-metric payload ------------------------------------------------------------


def test_eval_metric_has_the_datadog_shape() -> None:
    from sevn.evals.export import datadog_body, eval_metric

    metric = eval_metric(
        traceparent=_TRACEPARENT,
        evaluator="LLMJudge",
        score=0.8,
        passed=True,
        reason="addressed the request",
        kind="online",
        suite="online",
        ml_app="sevnd",
        timestamp_ms=1_765_700_000_000,
    )
    assert metric["join_on"] == {"span": {"span_id": _SPAN_DEC, "trace_id": _TRACE_DEC}}
    assert metric["ml_app"] == "sevnd"
    assert metric["timestamp_ms"] == 1_765_700_000_000
    assert metric["metric_type"] == "score"
    assert metric["score_value"] == pytest.approx(0.8)
    assert "boolean_value" not in metric
    assert metric["assessment"] == "pass"
    assert metric["label"] == "LLMJudge"
    assert metric["reasoning"] == "addressed the request"
    tags = metric["tags"]
    assert isinstance(tags, list)
    assert {"source:otel", "sevn.eval.kind:online", "sevn.eval.suite:online"} <= set(tags)
    body = datadog_body([metric])
    assert body == {"data": {"type": "evaluation_metric", "attributes": {"metrics": [metric]}}}


def test_eval_metric_without_a_score_is_boolean() -> None:
    from sevn.evals.export import eval_metric

    metric = eval_metric(
        traceparent=_TRACEPARENT,
        evaluator="Contains",
        score=None,
        passed=False,
        reason="missing 'done'",
        kind="offline",
        suite="inbox",
        ml_app="sevnd",
        timestamp_ms=1,
    )
    assert metric["metric_type"] == "boolean"
    assert metric["boolean_value"] is False
    assert "score_value" not in metric
    assert metric["assessment"] == "fail"
    assert "sevn.eval.suite:inbox" in metric["tags"]  # type: ignore[operator]


def test_eval_metric_with_only_a_score_has_no_assessment() -> None:
    from sevn.evals.export import eval_metric

    metric = eval_metric(
        traceparent=_TRACEPARENT,
        evaluator="message.intent",
        score=0.75,
        passed=None,
        reason="",
        kind="decisions",
        suite="decisions",
        ml_app="sevnd",
        timestamp_ms=1,
    )
    assert metric["metric_type"] == "score"
    assert "assessment" not in metric


def test_eval_metric_needs_a_score_or_a_verdict() -> None:
    from sevn.evals.export import eval_metric

    with pytest.raises(ValueError, match="score"):
        eval_metric(
            traceparent=_TRACEPARENT,
            evaluator="CostBelow",
            score=None,
            passed=None,
            reason="cost unknown",
            kind="offline",
            suite="s",
            ml_app="sevnd",
            timestamp_ms=1,
        )


@pytest.mark.parametrize(
    "evaluator", ["LLMJudge", "message.intent", "1st-check", "has space!", "x" * 150, "Ünïcode"]
)
def test_eval_metric_label_meets_datadog_rules(evaluator: str) -> None:
    from sevn.evals.export import eval_metric

    metric = eval_metric(
        traceparent=_TRACEPARENT,
        evaluator=evaluator,
        score=1.0,
        passed=True,
        reason="",
        kind="offline",
        suite="s",
        ml_app="sevnd",
        timestamp_ms=1,
    )
    label = metric["label"]
    assert isinstance(label, str)
    assert _LABEL.fullmatch(label), label
    assert len(label) <= 100


def test_eval_metric_reasoning_is_scrubbed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.evals.export import eval_metric
    from support.botcore import arm_configured
    from support.canary import canary

    arm_configured(monkeypatch, tmp_path)
    key = fake_key()
    with canary() as probe:
        metric = eval_metric(
            traceparent=_TRACEPARENT,
            evaluator="LLMJudge",
            score=0.1,
            passed=False,
            reason=f"it printed {probe.value} and {key}",
            kind="online",
            suite="online",
            ml_app="sevnd",
            timestamp_ms=1,
        )
        text = json.dumps(metric)
        assert probe.value not in text
        assert key not in text


# --- online: spans, link and intake --------------------------------------------------------


async def test_online_score_is_a_span_linked_to_the_turn_and_sent_to_datadog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    intake = Intake()
    api_key = secrets.token_hex(16)
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Summary."}]]))
    _install(intake, passed=True, score=0.9, reason="good")
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", api_key)
        bot, turn = await _scored_turn(tmp_path, client)
    spans = finished(span_exporter)
    turn_span = one(spans, "turn")
    run_span = one(spans, "eval.run")
    score_span = one(spans, "eval.score")
    run_attrs = dict(run_span.attributes or {})
    assert run_attrs["sevn.eval.kind"] == "online"
    assert run_attrs["sevn.eval.suite"] == "online"
    assert run_attrs["sevn.bot_id"] == bot["id"]
    assert run_attrs["sevn.runtime"] == "pydantic_ai"
    attrs = dict(score_span.attributes or {})
    assert attrs["sevn.eval.evaluator"] == "LLMJudge"
    assert attrs["sevn.eval.passed"] is True
    assert attrs["sevn.eval.score"] == pytest.approx(0.9)
    assert "sevn.eval.reason" not in attrs, "capture_content is off by default"
    assert "sevn.content.text" not in attrs
    assert attrs["sevn.content.size"] == len(b"good")
    assert attrs["sevn.content.sha256"] == hashlib.sha256(b"good").hexdigest()
    assert attrs["sevn.turn_id"] == turn["id"]
    assert score_span.parent is not None
    assert score_span.parent.span_id == run_span.context.span_id
    links = list(score_span.links)
    assert len(links) == 1
    assert links[0].context.trace_id == turn_span.context.trace_id
    (stored,) = scores(tmp_path)
    assert stored["trace_id"] == trace_hex(turn_span)
    assert len(intake.requests) == 1
    request = intake.requests[0]
    assert request.method == "POST"
    assert str(request.url) == _INTAKE
    assert request.headers["DD-API-KEY"] == api_key
    assert request.headers["Content-Type"].startswith("application/json")
    (body,) = intake.bodies()
    assert body["data"]["type"] == "evaluation_metric"
    (metric,) = body["data"]["attributes"]["metrics"]
    assert metric["join_on"]["span"]["trace_id"] == str(turn_span.context.trace_id)
    assert metric["join_on"]["span"]["span_id"].isdigit()
    assert "reasoning" not in metric
    assert metric["ml_app"] == "sevnd"
    assert metric["label"] == "LLMJudge"
    assert "source:otel" in metric["tags"]
    assert api_key not in intake.text()


async def test_no_datadog_post_without_a_datadog_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    intake = Intake()
    install_agent(agent_model({}))
    _install(intake)
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        await _scored_turn(tmp_path, client)
    assert intake.requests == []
    assert named(finished(span_exporter), "eval.score"), "spans are still exported"


async def test_no_datadog_post_without_the_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    intake = Intake()
    install_agent(agent_model({}))
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        with loguru_warnings() as records:
            _bot, turn = await _scored_turn(tmp_path, client)
    assert turn["status"] == "done"
    assert intake.requests == []
    assert len(scores(tmp_path)) == 1, "the score is still stored"
    assert [r for r in records if str(r["name"]).startswith("sevn.evals")] == []


@pytest.mark.parametrize("failure", ["status", "error"])
async def test_a_datadog_failure_never_affects_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any, failure: str
) -> None:
    import httpx

    intake = Intake(status=500) if failure == "status" else Intake(error=httpx.ConnectError("down"))
    install_agent(agent_model({}))
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        with loguru_warnings() as records:
            _bot, turn = await _scored_turn(tmp_path, client)
    assert turn["status"] == "done"
    assert len(intake.requests) == 1, "a failed send is dropped, not retried in a loop"
    assert len(scores(tmp_path)) == 1
    eval_warnings = [r for r in records if str(r["name"]).startswith("sevn.evals")]
    assert len(eval_warnings) == 1


# --- offline: spans ------------------------------------------------------------------------


async def test_offline_run_spans_link_each_score_to_its_case_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.evals.agents import run
    from sevn.evals.datasets import load_dataset

    path = write_dataset(
        tmp_path / "inbox.yaml",
        "cases:\n"
        "  - name: first\n    inputs:\n      text: First task\n"
        "    evaluators:\n      - Contains: ok\n"
        "  - name: second\n    inputs:\n      text: Second task\n"
        "    evaluators:\n      - Contains: ok\n",
    )
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_, client):
        bot = await create_bot(client)
        result = await asyncio.wait_for(
            run(load_dataset(path), bot["id"], model="anthropic:claude-haiku-4-5"), 60
        )
    spans = finished(span_exporter)
    run_span = one(spans, "eval.run")
    attrs = dict(run_span.attributes or {})
    assert attrs["sevn.eval.kind"] == "offline"
    assert attrs["sevn.eval.suite"] == "inbox"
    assert attrs["sevn.bot_id"] == bot["id"]
    assert attrs["sevn.runtime"] == "pydantic_ai"
    assert attrs["gen_ai.request.model"] == "anthropic:claude-haiku-4-5"
    turn_traces = {span.context.trace_id for span in named(spans, "turn")}
    score_spans = named(spans, "eval.score")
    assert len(score_spans) == 2
    linked = set()
    for span in score_spans:
        assert span.parent is not None and span.parent.span_id == run_span.context.span_id
        (link,) = span.links
        linked.add(link.context.trace_id)
    assert linked == turn_traces
    stored = {row["trace_id"] for row in scores(tmp_path, result.run_id)}
    assert stored == {format(trace, "032x") for trace in turn_traces}


async def test_no_eval_spans_and_no_errors_while_tracing_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, otel_clean: None
) -> None:
    install_agent(agent_model({}))
    _install(None)
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        _bot, turn = await _scored_turn(tmp_path, client)
    assert turn["status"] == "done"
    (stored,) = scores(tmp_path)
    assert stored["trace_id"] is None


# --- K-CANARY across spans, reports and the intake -------------------------------------------


async def test_secret_in_a_judge_reason_never_leaves_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.evals.report import write_report
    from support.canary import canary

    intake = Intake()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Done."}]]))
    config = evals_toml(evals=_ALL, extra=_DATADOG + _CAPTURE)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        with canary() as probe:
            _install(intake, passed=False, score=0.0, reason=f"the reply leaked {probe.value}")
            await _scored_turn(tmp_path, client, "check the deploy")
            (row,) = runs(tmp_path, "kind = 'online'")
            json_path, md_path = await write_report(row["id"])
            assert intake.requests, "the score was sent"
            assert probe.value not in intake.text()
            (metric,) = _metrics(intake)
            assert metric["reasoning"].startswith("the reply leaked "), "only the secret is masked"
            score_span = one(finished(span_exporter), "eval.score")
            exported = str(dict(score_span.attributes or {})["sevn.eval.reason"])
            assert exported.startswith("the reply leaked ")
            for span in finished(span_exporter):
                assert probe.value not in json.dumps(dict(span.attributes or {}), default=str)
                for link in span.links:
                    assert probe.value not in json.dumps(dict(link.attributes or {}), default=str)
            assert all(probe.value not in str(item["reason"]) for item in scores(tmp_path))
            assert probe.value not in json_path.read_text(encoding="utf-8")
            assert probe.value not in md_path.read_text(encoding="utf-8")
            assert json_path.parent == reports_dir(tmp_path)
            probe.assert_absent(probe.value)


async def test_export_scrubs_a_reason_that_was_stored_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    """The export masks secrets itself. A score with no turn is joined to its own span."""
    from sevn.evals.export import export_run
    from support.canary import canary

    intake = Intake()
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG + _CAPTURE)
    async with evals_host(tmp_path, monkeypatch, config):
        store_secret("datadog/api_key", secrets.token_hex(16))
        with canary() as probe:
            run_id = insert_run(tmp_path, kind="offline", suite="raw")
            insert_score(tmp_path, run_id, evaluator="Contains", reason=f"missing {probe.value}")
            await export_run(run_id)
            score_span = one(finished(span_exporter), "eval.score")
            reason = str(dict(score_span.attributes or {})["sevn.eval.reason"])
            (metric,) = _metrics(intake)
            for text in (reason, str(metric["reasoning"])):
                assert text.startswith("missing ")
                assert probe.value not in text
            assert probe.value not in intake.text()
    assert metric["join_on"]["span"] == _decimal_ids(score_span)
    assert list(score_span.links) == []


# --- reasons follow capture_content ----------------------------------------------------------


@pytest.mark.parametrize("capture", [False, True])
async def test_a_reason_is_exported_only_with_capture_content_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any, capture: bool
) -> None:
    reason = "it quoted the meeting notes"
    intake = Intake()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Summary."}]]))
    _install(intake, passed=True, score=0.9, reason=reason)
    config = evals_toml(evals=_ALL, extra=_DATADOG + (_CAPTURE if capture else ""))
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        await _scored_turn(tmp_path, client)
    spans = finished(span_exporter)
    attrs = dict(one(spans, "eval.score").attributes or {})
    (metric,) = _metrics(intake)
    assert [row["reason"] for row in scores(tmp_path)] == [reason], "the database keeps it"
    if capture:
        assert attrs["sevn.eval.reason"] == reason
        assert metric["reasoning"] == reason
        return
    assert "reasoning" not in metric
    assert reason not in intake.text()
    for span in spans:
        assert reason not in json.dumps(dict(span.attributes or {}), default=str), span.name


# --- what a Datadog score joins ---------------------------------------------------------------


async def test_an_online_score_joins_the_agent_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    intake = Intake()
    install_agent(agent_model({}))
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        await _scored_turn(tmp_path, client)
    spans = finished(span_exporter)
    turn_span, job_span = one(spans, "turn"), one(spans, "job")
    agent_span = _agent_span(spans, turn_span)
    assert len({span.context.span_id for span in (agent_span, turn_span, job_span)}) == 3
    (metric,) = _metrics(intake)
    assert metric["join_on"]["span"] == _decimal_ids(agent_span)
    (link,) = one(spans, "eval.score").links
    assert link.context.span_id == job_span.context.span_id, "the OTel link stays on the job"
    assert link.context.trace_id == job_span.context.trace_id


async def test_offline_scores_join_the_agent_span_of_their_own_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.evals.agents import run
    from sevn.evals.datasets import load_dataset

    intake = Intake()
    path = write_dataset(
        tmp_path / "inbox.yaml",
        "cases:\n"
        "  - name: first\n    inputs:\n      text: First task\n"
        "    evaluators:\n      - Contains: ok\n"
        "  - name: second\n    inputs:\n      text: Second task\n"
        "    evaluators:\n      - Contains: ok\n",
    )
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    _install(intake)
    async with evals_host(tmp_path, monkeypatch, evals_toml(extra=_DATADOG)) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        bot = await create_bot(client)
        await asyncio.wait_for(run(load_dataset(path), bot["id"]), 60)
    spans = finished(span_exporter)
    turns = {dict(span.attributes or {})["sevn.turn_id"]: span for span in named(spans, "turn")}
    jobs = {span.context.trace_id: span for span in named(spans, "job")}
    score_spans = named(spans, "eval.score")
    expected = []
    for span in score_spans:
        turn_span = turns[dict(span.attributes or {})["sevn.turn_id"]]
        expected.append(_decimal_ids(_agent_span(spans, turn_span)))
        (link,) = span.links
        assert link.context.span_id == jobs[turn_span.context.trace_id].context.span_id
    assert len({item["span_id"] for item in expected}) == 2
    assert [metric["join_on"]["span"] for metric in _metrics(intake)] == expected


async def test_a_score_without_an_agent_span_joins_the_job_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.evals import export

    asked: list[str] = []

    def no_agent_span(turn_id: str) -> None:
        asked.append(turn_id)

    monkeypatch.setattr(export, "agent_traceparent", no_agent_span)
    intake = Intake()
    install_agent(agent_model({}))
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        _bot, turn = await _scored_turn(tmp_path, client)
    assert asked == [turn["id"]]
    (metric,) = _metrics(intake)
    assert metric["join_on"]["span"] == _decimal_ids(one(finished(span_exporter), "job"))


def test_the_agent_span_map_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry import trace
    from sevn.observability import spans

    monkeypatch.setattr(spans, "_AGENT_SPANS_CAP", 2)
    monkeypatch.setattr(spans, "_agent_spans", {})

    def agent_run(turn_id: str) -> None:
        with spans.turn_span(
            None,
            turn_id=turn_id,
            job_id="job_1",
            agent_id="agent_1",
            bot_id="bot_1",
            runtime="pydantic_ai",
            model=None,
        ):
            spans.note_agent_span()
            assert spans.agent_traceparent(turn_id) is None, "the turn span is not an agent run"
            with trace.get_tracer("test").start_as_current_span("agent run"):
                spans.note_agent_span()

    with in_memory_spans():
        for turn_id in ("turn_a", "turn_b", "turn_c"):
            agent_run(turn_id)
    assert spans.agent_traceparent("turn_a") is None, "the oldest entry goes first"
    assert spans.agent_traceparent("turn_b") is not None
    assert spans.agent_traceparent("turn_c") is not None
    assert len(spans._agent_spans) == 2


async def test_a_missing_datadog_key_is_noted_once_per_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.log import logger

    records: list[Any] = []
    intake = Intake()
    install_agent(agent_model({}))
    _install(intake)
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        sink = logger.add(lambda message: records.append(message.record), level="INFO")
        try:
            await _scored_turn(tmp_path, client)
            await _scored_turn(tmp_path, client, "and again")
        finally:
            logger.complete()
            logger.remove(sink)
    assert len(runs(tmp_path, "kind = 'online'")) == 2
    assert intake.requests == []
    noted = [record for record in records if "Datadog" in str(record["message"])]
    assert [(record["level"].name, record["message"]) for record in noted] == [("INFO", _NO_KEY)]
