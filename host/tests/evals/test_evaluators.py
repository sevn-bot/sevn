"""Evaluators and judges (plan 0095 D2).

Contract under test: ``sevn.evals.evaluators`` — ``AgentOutcome``, the deterministic
evaluators, ``LLMJudge`` (with ``use_judge_model``) and ``JevJudge`` (judge-jev,
faked by ``fakes.fake_judge_jev``). Each evaluator is a ``pydantic_evals``
``Evaluator``; a pass/fail result is an ``EvaluationReason`` with a reason, and a
skipped evaluation returns an empty mapping. No test calls a model or the network.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured
from support.evals import (
    JudgeCalls,
    agent_ctx,
    clear_fakes,
    judge_model,
    verdict_reason,
    verdict_value,
    verdicts,
)
from support.observability import loguru_warnings, store_secret


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    arm_configured(monkeypatch, tmp_path)
    try:
        yield tmp_path
    finally:
        clear_fakes()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "work" / "case"
    (folder / "out").mkdir(parents=True)
    (folder / "out" / "report.txt").write_text("total: 42\n", encoding="utf-8")
    (tmp_path / "work" / "outside.txt").write_text("total: 42\n", encoding="utf-8")
    return folder


async def _run(evaluator: object, ctx: object) -> object:
    from pydantic_evals.evaluators import Evaluator

    assert isinstance(evaluator, Evaluator)
    return await evaluator.evaluate_async(ctx)  # type: ignore[arg-type]


# --- shape ---------------------------------------------------------------------------


def test_every_evaluator_is_a_pydantic_evals_evaluator() -> None:
    from pydantic_evals.evaluators import Evaluator
    from sevn.evals import evaluators

    names = [
        "Contains",
        "Regex",
        "FileExists",
        "FileContains",
        "ToolCalled",
        "NoToolCalled",
        "FinishedWithin",
        "CostBelow",
        "LLMJudge",
        "JevJudge",
    ]
    for name in names:
        cls = getattr(evaluators, name)
        assert issubclass(cls, Evaluator), name
        assert cls.get_serialization_name() == name
        assert cls in evaluators.EVALUATORS, name


# --- deterministic evaluators: pass and fail ------------------------------------------


def _deterministic_cases() -> list[tuple[str, dict[str, object], dict[str, object], bool]]:
    """(evaluator, constructor kwargs, outcome kwargs, expected pass)."""
    return [
        ("Contains", {"value": "done"}, {"text": "All done here."}, True),
        ("Contains", {"value": "done"}, {"text": "Still working."}, False),
        ("Regex", {"pattern": r"^total: \d+$"}, {"text": "total: 42"}, True),
        ("Regex", {"pattern": r"^total: \d+$"}, {"text": "no total"}, False),
        ("FileExists", {"path": "out/report.txt"}, {}, True),
        ("FileExists", {"path": "out/missing.txt"}, {}, False),
        ("FileContains", {"path": "out/report.txt", "value": "42"}, {}, True),
        ("FileContains", {"path": "out/report.txt", "value": "99"}, {}, False),
        ("FileContains", {"path": "out/missing.txt", "value": "42"}, {}, False),
        ("ToolCalled", {"name": "shell"}, {"tool_calls": ["read", "shell"]}, True),
        ("ToolCalled", {"name": "shell"}, {"tool_calls": ["read"]}, False),
        ("ToolCalled", {"name": "shell", "min": 2}, {"tool_calls": ["shell"]}, False),
        ("ToolCalled", {"name": "shell", "min": 2}, {"tool_calls": ["shell", "shell"]}, True),
        ("ToolCalled", {"name": "shell", "max": 1}, {"tool_calls": ["shell", "shell"]}, False),
        ("ToolCalled", {"name": "shell", "min": 0, "max": 0}, {"tool_calls": []}, True),
        ("NoToolCalled", {"name": "shell"}, {"tool_calls": ["read"]}, True),
        ("NoToolCalled", {"name": "shell"}, {"tool_calls": ["read", "shell"]}, False),
        ("NoToolCalled", {}, {"tool_calls": []}, True),
        ("NoToolCalled", {}, {"tool_calls": ["read"]}, False),
        ("FinishedWithin", {"seconds": 30}, {"duration_s": 12.5}, True),
        ("FinishedWithin", {"seconds": 30}, {"duration_s": 30.0}, True),
        ("FinishedWithin", {"seconds": 30}, {"duration_s": 30.5}, False),
        ("CostBelow", {"usd": 0.10}, {"cost_usd": 0.02}, True),
        ("CostBelow", {"usd": 0.10}, {"cost_usd": 0.25}, False),
    ]


@pytest.mark.parametrize(
    ("name", "kwargs", "outcome", "expected"),
    _deterministic_cases(),
    ids=[
        f"{row[0]}-{index}-{'pass' if row[3] else 'fail'}"
        for index, row in enumerate(_deterministic_cases())
    ],
)
async def test_deterministic_evaluator(
    home: Path,
    workspace: Path,
    name: str,
    kwargs: dict[str, object],
    outcome: dict[str, object],
    expected: bool,
) -> None:
    from sevn.evals import evaluators

    evaluator = getattr(evaluators, name)(**kwargs)
    ctx = agent_ctx(workspace=workspace, **outcome)  # type: ignore[arg-type]
    result = await _run(evaluator, ctx)
    assert verdict_value(result) is expected
    if not expected:
        assert verdict_reason(result) != "", f"{name} must say why it failed"


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/hosts", "out/../../outside.txt"])
async def test_file_evaluators_never_read_outside_the_workspace(
    home: Path, workspace: Path, path: str
) -> None:
    from sevn.evals.evaluators import FileContains, FileExists

    ctx = agent_ctx(workspace=workspace)
    assert verdict_value(await _run(FileExists(path=path), ctx)) is False
    assert verdict_value(await _run(FileContains(path=path, value="42"), ctx)) is False


async def test_file_evaluators_skip_without_a_workspace(home: Path) -> None:
    from sevn.evals.evaluators import FileContains, FileExists

    ctx = agent_ctx(workspace=None)
    assert await _run(FileExists(path="out/report.txt"), ctx) == {}
    assert await _run(FileContains(path="out/report.txt", value="42"), ctx) == {}


async def test_cost_below_skips_when_cost_is_unknown(home: Path) -> None:
    from sevn.evals.evaluators import CostBelow

    result = await _run(CostBelow(usd=0.01), agent_ctx(cost_usd=None))
    assert result == {}, "an unknown cost is skipped, never a pass or a fail"


async def test_contains_reads_the_reply_text_not_the_tool_calls(home: Path) -> None:
    from sevn.evals.evaluators import Contains

    ctx = agent_ctx(text="nothing here", tool_calls=["done"])
    assert verdict_value(await _run(Contains(value="done"), ctx)) is False


# --- LLMJudge -------------------------------------------------------------------------


@pytest.mark.parametrize(("passed", "score"), [(True, 0.9), (False, 0.2)])
async def test_llm_judge_uses_the_injected_judge_model(
    home: Path, passed: bool, score: float
) -> None:
    from sevn.evals.evaluators import LLMJudge, use_judge_model

    calls = JudgeCalls()
    use_judge_model(judge_model(passed=passed, score=score, reason="graded", calls=calls))
    ctx = agent_ctx("The capital of France is Paris.", inputs={"text": "Capital of France?"})
    result = await _run(LLMJudge(rubric="Is the answer factually correct?"), ctx)
    values = [getattr(item, "value", item) for item in verdicts(result)]
    assert passed in values
    reasons = [getattr(item, "reason", None) for item in verdicts(result)]
    assert "graded" in reasons
    prompt = calls.joined()
    assert "Is the answer factually correct?" in prompt
    assert "The capital of France is Paris." in prompt
    assert "Capital of France?" in prompt, "the judge sees the request as well as the reply"


async def test_llm_judge_scrubs_what_it_sends(home: Path) -> None:
    from sevn.evals.evaluators import LLMJudge, use_judge_model
    from support.canary import canary

    calls = JudgeCalls()
    use_judge_model(judge_model(calls=calls))
    with canary() as probe:
        ctx = agent_ctx(f"the token is {probe.value}", inputs={"text": f"keep {probe.value}"})
        await _run(LLMJudge(rubric="Is it fine?"), ctx)
        assert calls.prompts
        assert probe.value not in calls.joined()
        probe.assert_absent(probe.value)


async def test_llm_judge_reason_is_scrubbed(home: Path) -> None:
    from sevn.evals.evaluators import LLMJudge, use_judge_model
    from support.canary import canary

    with canary() as probe:
        use_judge_model(judge_model(reason=f"it repeated {probe.value}"))
        result = await _run(LLMJudge(rubric="Is it fine?"), agent_ctx("fine"))
        reasons = " ".join(str(getattr(item, "reason", "")) for item in verdicts(result))
        assert reasons != ""
        assert probe.value not in reasons


# --- JevJudge (judge-jev) -------------------------------------------------------------


def _jev_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: object) -> Path:
    from fakes.fake_judge_jev import install

    bin_dir = tmp_path / "bin"
    log = install(bin_dir, **kwargs)  # type: ignore[arg-type]
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return log


@pytest.mark.parametrize(("verdict", "expected"), [("pass", True), ("fail", False)])
async def test_jev_judge_maps_the_verdict(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, expected: bool
) -> None:
    from fakes.fake_judge_jev import calls
    from sevn.evals.evaluators import JevJudge

    log = _jev_on_path(tmp_path, monkeypatch, verdict=verdict, code=0 if expected else 1)
    ctx = agent_ctx("Paris is the capital.", inputs={"text": "Capital of France?"})
    result = await _run(JevJudge(rubric="Is the answer correct and complete?"), ctx)
    assert verdict_value(result) is expected
    recorded = calls(log)
    assert len(recorded) == 1
    blob = str(recorded[0])
    assert "Is the answer correct and complete?" in blob
    assert "Paris is the capital." in blob


async def test_jev_judge_skips_when_judge_jev_is_missing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.evaluators import JevJudge

    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    result = await _run(JevJudge(rubric="Is it right?"), agent_ctx("yes"))
    assert result == {}, "a missing judge-jev is skipped, never a pass"


async def test_jev_judge_without_a_verdict_is_not_a_pass(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.evaluators import JevJudge

    _jev_on_path(tmp_path, monkeypatch, verdict="", code=10)
    result = await _run(JevJudge(rubric="Is it right?"), agent_ctx("yes"))
    assert all(getattr(item, "value", item) is not True for item in verdicts(result))


@pytest.mark.parametrize("ending", ["limit", "cancel"])
async def test_a_hanging_judge_jev_ends_as_an_error_and_is_stopped(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """MC-194e7f: past the limit the verdict is an error, and no process is left behind."""
    from sevn.evals.evaluators import JevJudge

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pids = tmp_path / "pids"
    shim = bin_dir / "judge-jev"
    shim.write_text(f"#!/bin/sh\nsleep 60 &\necho $$ $! > '{pids}'\nwait\n", encoding="utf-8")
    shim.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    judged = _run(JevJudge(rubric="Is it right?"), agent_ctx("yes"))
    if ending == "limit":
        monkeypatch.setattr("sevn.evals.judge.JUDGE_TIMEOUT_S", 1.0)
        result = await asyncio.wait_for(judged, timeout=15)
        assert getattr(result, "reason", None) == "judge-jev error: no verdict within 1s"
    else:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(judged, timeout=2)
    for pid in pids.read_text(encoding="utf-8").split():
        for _ in range(50):
            if not _alive(int(pid)):
                break
            await asyncio.sleep(0.1)
        assert not _alive(int(pid)), "judge-jev and its children are stopped"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_jev_judge_scrubs_the_reply_it_sends(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.evaluators import JevJudge
    from support.canary import canary

    log = _jev_on_path(tmp_path, monkeypatch)
    with canary() as probe:
        await _run(JevJudge(rubric="Is it right?"), agent_ctx(f"secret {probe.value}"))
        text = log.read_text(encoding="utf-8")
        assert text != ""
        assert probe.value not in text


# --- the jev key in judge-jev's environment (755ecb5) ------------------------------------

_JEV_KEY = "provider/typesafe"
_INHERITED = "SEVN_TEST_INHERITED"
_jev_callers = pytest.mark.parametrize("caller", ["run_judge_jev", "score_routes"])


async def _judge(caller: str) -> str | None:
    """Call judge-jev through ``caller``. Returns the verdict, ``None`` when there is none."""
    from sevn.evals.judge import RouteScore, run_judge_jev, score_routes

    if caller == "run_judge_jev":
        return (await run_judge_jev("Is it right?", "Paris.", {"request": "Capital?"})).verdict
    row = RouteScore("a new task", "new_request", "new_request", "none", "none")
    return (await score_routes([row])).get("verdict")


def _one_call(log: Path) -> dict[str, Any]:
    from fakes.fake_judge_jev import calls

    (recorded,) = calls(log)
    return recorded


@_jev_callers
async def test_judge_jev_gets_the_stored_key_in_its_environment_only(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    from fakes.fake_judge_jev import key_hash
    from sevn.log import logger

    key = secrets.token_urlsafe(32)
    store_secret(_JEV_KEY, key)
    monkeypatch.setenv(_INHERITED, "1")
    log = _jev_on_path(tmp_path, monkeypatch)
    before = dict(os.environ)
    records: list[str] = []
    sink = logger.add(lambda message: records.append(f"{message}{message.record}"), level=0)
    try:
        assert await _judge(caller) == "pass"
        logger.info("the sink is live")
    finally:
        logger.complete()
        logger.remove(sink)
    recorded = _one_call(log)
    assert recorded["key_sha256"] == key_hash(key)
    assert _INHERITED not in recorded["env_names"], "only the sandbox allow-list is inherited"
    assert "PATH" in recorded["env_names"]
    assert recorded["files"], "the payload file was recorded"
    assert key not in str(recorded["argv"])
    assert key not in str(recorded["files"])
    assert key not in log.read_text(encoding="utf-8")
    assert any("the sink is live" in text for text in records)
    assert all(key not in text for text in records)
    assert dict(os.environ) == before, "the host's own environment is unchanged"


@_jev_callers
async def test_judge_jev_runs_without_a_key_when_none_is_stored(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    log = _jev_on_path(tmp_path, monkeypatch)
    with loguru_warnings() as records:
        assert await _judge(caller) == "pass"
    assert _one_call(log)["key_sha256"] is None
    assert records == [], "no key is a normal setup"


@_jev_callers
@pytest.mark.parametrize("kind", ["locked", "value_error"])
async def test_judge_jev_survives_a_failing_secret_store(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str, kind: str
) -> None:
    from sevn.decisions import jev
    from sevn.secrets.errors import SecretsLocked

    marker = f"marker-{secrets.token_hex(8)}"
    error: Exception = SecretsLocked() if kind == "locked" else ValueError(marker)

    def broken(*_args: object, **_kwargs: object) -> Any:
        raise error

    monkeypatch.setattr(jev, "open_backend", broken)
    log = _jev_on_path(tmp_path, monkeypatch)
    with loguru_warnings() as records:
        assert await _judge(caller) == "pass"
    assert _one_call(log)["key_sha256"] is None
    (record,) = records
    assert str(error) not in f"{record['message']}{record['extra']}{record['exception']}"


@_jev_callers
async def test_an_environment_key_wins_over_the_stored_one(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    from fakes.fake_judge_jev import key_hash

    stored, exported = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    store_secret(_JEV_KEY, stored)
    monkeypatch.setenv("TYPESAFE_API_KEY", exported)
    log = _jev_on_path(tmp_path, monkeypatch)
    assert await _judge(caller) == "pass"
    assert _one_call(log)["key_sha256"] == key_hash(exported)


# --- judge-jev's environment is the sandbox allow-list (WV F1, d06b1b3) ------------------

_HOST_SECRETS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LOGFIRE_TOKEN", "SEVN_SECRET_X")


@_jev_callers
@pytest.mark.parametrize("source", ["environment", "stored", "failing_store"])
async def test_judge_jev_gets_the_allow_list_and_the_jev_key_only(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str, source: str
) -> None:
    from fakes.fake_judge_jev import key_hash
    from sevn.decisions import jev

    planted = {name: secrets.token_urlsafe(24) for name in _HOST_SECRETS}
    for name, value in planted.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    exported, stored = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    store_secret(_JEV_KEY, stored)
    if source == "environment":
        monkeypatch.setenv("TYPESAFE_API_KEY", exported)
    if source == "failing_store":

        def broken(*_args: object, **_kwargs: object) -> Any:
            raise ValueError("the store is gone")

        monkeypatch.setattr(jev, "open_backend", broken)
    log = _jev_on_path(tmp_path, monkeypatch)
    with loguru_warnings() as records:
        assert await _judge(caller) == "pass"
    recorded = _one_call(log)
    names = set(recorded["env_names"])
    assert names.isdisjoint(_HOST_SECRETS), sorted(names & set(_HOST_SECRETS))
    assert {"PATH", "HOME"} <= names
    text = log.read_text(encoding="utf-8")
    assert all(value not in text for value in planted.values())
    expected = {"environment": exported, "stored": stored, "failing_store": None}[source]
    assert recorded["key_sha256"] == (None if expected is None else key_hash(expected))
    assert len(records) == (1 if source == "failing_store" else 0)
