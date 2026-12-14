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
    install_agent,
    judge_model,
    reports_dir,
    runs,
    scores,
    send,
    write_dataset,
)
from support.observability import loguru_warnings, store_secret
from support.spans import finished, named, one, trace_hex

W5 = pytest.mark.xfail(strict=False, reason="green after W5")

_ALL = "sample_ratio = 1.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
_TRACE_DEC = str(int("0af7651916cd43dd8448eb211c80319c", 16))
_SPAN_DEC = str(int("b7ad6b7169203331", 16))
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_INTAKE = "https://api.datadoghq.eu/api/intake/llm-obs/v2/eval-metric"
_DATADOG = '[observability]\npreset = "datadog-agentless"\ndatadog_site = "datadoghq.eu"\n'


@pytest.fixture(autouse=True)
def _fakes() -> Iterator[None]:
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
    from support.chat import poll_rows

    bot = await create_bot(client)
    sent = await send(client, bot["id"], text)
    rows = await poll_rows(
        home,
        "SELECT id, status FROM turns WHERE job_ids LIKE ?",
        (f"%{sent['job_id']}%",),
        lambda found: bool(found) and found[-1]["status"] in {"done", "failed"},
    )
    await drain_online()
    return bot, dict(rows[-1])


# --- the eval-metric payload ------------------------------------------------------------


@W5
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


@W5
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


@W5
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


@W5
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


@W5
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


@W5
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


@W5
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
    assert attrs["sevn.eval.reason"] == "good"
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
    assert metric["ml_app"] == "sevnd"
    assert metric["label"] == "LLMJudge"
    assert "source:otel" in metric["tags"]
    assert api_key not in intake.text()


@W5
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


@W5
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
    assert len([r for r in records if str(r["name"]).startswith("sevn.evals")]) <= 1


@W5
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


@W5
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


@W5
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


@W5
async def test_secret_in_a_judge_reason_never_leaves_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from sevn.evals.report import write_report
    from support.canary import canary

    intake = Intake()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Done."}]]))
    config = evals_toml(evals=_ALL, extra=_DATADOG)
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        store_secret("datadog/api_key", secrets.token_hex(16))
        with canary() as probe:
            _install(intake, passed=False, score=0.0, reason=f"the reply leaked {probe.value}")
            await _scored_turn(tmp_path, client, "check the deploy")
            (row,) = runs(tmp_path, "kind = 'online'")
            json_path, md_path = await write_report(row["id"])
            assert intake.requests, "the score was sent"
            assert probe.value not in intake.text()
            for span in finished(span_exporter):
                assert probe.value not in json.dumps(dict(span.attributes or {}), default=str)
                for link in span.links:
                    assert probe.value not in json.dumps(dict(link.attributes or {}), default=str)
            assert all(probe.value not in str(item["reason"]) for item in scores(tmp_path))
            assert probe.value not in json_path.read_text(encoding="utf-8")
            assert probe.value not in md_path.read_text(encoding="utf-8")
            assert json_path.parent == reports_dir(tmp_path)
            probe.assert_absent(probe.value)
