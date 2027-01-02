"""Online scoring of finished turns and routing corrections (plan 0095 D4).

Contract under test: ``Settings.evals`` (``EvalsSettings``), the master switch
``Settings.decisions.evals_on``, ``sevn.evals.online`` (``maybe_sample``,
``score_turn``, ``drain``, ``record_correction``), the sampling hook after the
``done`` commit in ``runtime/turn.py`` and the correction hook in
``decisions/log.py::mark_corrected``. The agent and the judge are scripted fakes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured, upgrade_home
from support.chat import fetch_all, poll_rows
from support.evals import (
    DEFAULT_ONLINE_RUBRIC,
    JudgeCalls,
    agent_model,
    bot_datasets,
    clear_fakes,
    corrections_file,
    create_bot,
    drain_online,
    evals_host,
    evals_toml,
    finished_turn,
    insert_run,
    insert_score,
    install_agent,
    judge_model,
    runs,
    scores,
    send,
    write_config,
    write_dataset,
)
from support.observability import loguru_warnings

_ALL = "sample_ratio = 1.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"


@pytest.fixture(autouse=True)
def _fakes() -> Iterator[None]:
    try:
        yield
    finally:
        clear_fakes()


class _SeededDraws(random.SystemRandom):
    """Sampling draws that repeat for a seed, spread evenly over [0, 1)."""

    def __init__(self, seed: int) -> None:
        super().__init__()
        self._seed = seed
        self._drawn = 0

    def random(self) -> float:
        self._drawn += 1
        digest = hashlib.sha256(f"{self._seed}:{self._drawn}".encode()).digest()
        return int.from_bytes(digest[:6], "big") / 2**48


def _rng(seed: int) -> random.Random:
    return _SeededDraws(seed)


def _use_judge(model: Any) -> None:
    from sevn.evals.evaluators import use_judge_model

    use_judge_model(model)


def _online_runs(home: Path) -> list[dict[str, Any]]:
    return runs(home, kind="online")


# --- config ----------------------------------------------------------------------------


def test_evals_settings_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.config import EvalsSettings, Settings

    arm_configured(monkeypatch, tmp_path)
    settings = Settings.load()
    assert settings.decisions.evals_on is False
    assert isinstance(settings.evals, EvalsSettings)
    assert settings.evals.sample_ratio == pytest.approx(0.05)
    assert settings.evals.max_online_per_hour == 20
    assert settings.evals.budget_usd_per_day == pytest.approx(1.00)
    assert isinstance(settings.evals.judge_model, str)
    assert set(EvalsSettings.model_fields) == {
        "sample_ratio",
        "judge_model",
        "max_online_per_hour",
        "budget_usd_per_day",
    }, "the master switch stays decisions.evals_on; [evals] holds only the knobs"


def test_evals_settings_are_read_from_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings

    arm_configured(monkeypatch, tmp_path)
    write_config(
        tmp_path,
        evals_toml(
            evals='sample_ratio = 0.5\njudge_model = "anthropic:claude-haiku-4-5"\n'
            "max_online_per_hour = 3\nbudget_usd_per_day = 0.25"
        ),
    )
    settings = Settings.load()
    assert settings.decisions.evals_on is True
    assert settings.evals.sample_ratio == pytest.approx(0.5)
    assert settings.evals.judge_model == "anthropic:claude-haiku-4-5"
    assert settings.evals.max_online_per_hour == 3
    assert settings.evals.budget_usd_per_day == pytest.approx(0.25)


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ("sample_ratio = 1.5", "evals.sample_ratio"),
        ("sample_ratio = -0.1", "evals.sample_ratio"),
        ("max_online_per_hour = -1", "evals.max_online_per_hour"),
        ("budget_usd_per_day = -1.0", "evals.budget_usd_per_day"),
    ],
)
def test_invalid_evals_settings_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, field: str
) -> None:
    from sevn.config import Settings
    from sevn.errors import ConfigError

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml(evals=line))
    with pytest.raises(ConfigError) as caught:
        Settings.load()
    assert field in str(caught.value)


# --- the switch ------------------------------------------------------------------------


async def test_maybe_sample_while_off_starts_no_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals import online

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml(on=False, evals=_ALL))
    await upgrade_home(tmp_path)
    called: list[str] = []

    async def spy(turn_id: str) -> None:
        called.append(turn_id)

    monkeypatch.setattr(online, "score_turn", spy)
    before = set(asyncio.all_tasks())
    for index in range(20):
        assert online.maybe_sample(f"turn_{index}", rng=_rng(index)) is None
    await asyncio.sleep(0)
    assert set(asyncio.all_tasks()) - before == set()
    assert called == []


async def test_finished_turns_are_not_sampled_while_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = JudgeCalls()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "All done."}]]))
    _use_judge(judge_model(calls=calls))
    async with evals_host(tmp_path, monkeypatch, evals_toml(on=False, evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        turn = await finished_turn(tmp_path, client, bot["id"], "write the summary")
        await drain_online()
    assert turn["status"] == "done"
    assert runs(tmp_path) == []
    assert calls.prompts == []


async def test_sampling_ratio_is_respected_with_a_seeded_rng(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals import online

    arm_configured(monkeypatch, tmp_path)
    write_config(
        tmp_path,
        evals_toml(evals="sample_ratio = 0.25\nmax_online_per_hour = 100000"),
    )
    await upgrade_home(tmp_path)
    sampled: list[str] = []

    async def spy(turn_id: str) -> None:
        sampled.append(turn_id)

    monkeypatch.setattr(online, "score_turn", spy)

    async def draw(seed: int) -> list[str]:
        sampled.clear()
        rng = _rng(seed)
        for index in range(400):
            online.maybe_sample(f"turn_{index:03d}", rng=rng)
        await online.drain()
        return sorted(sampled)

    first = await draw(1234)
    assert 60 <= len(first) <= 140, len(first)
    assert await draw(1234) == first, "the same seed samples the same turns"
    assert await draw(99) != first


@pytest.mark.parametrize(("ratio", "expected"), [("0.0", 0), ("1.0", 50)])
async def test_sampling_ratio_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ratio: str, expected: int
) -> None:
    from sevn.evals import online

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml(evals=f"sample_ratio = {ratio}\nmax_online_per_hour = 1000"))
    await upgrade_home(tmp_path)
    sampled: list[str] = []

    async def spy(turn_id: str) -> None:
        sampled.append(turn_id)

    monkeypatch.setattr(online, "score_turn", spy)
    rng = _rng(7)
    for index in range(50):
        online.maybe_sample(f"turn_{index}", rng=rng)
    await online.drain()
    assert len(sampled) == expected


# --- scoring a finished turn --------------------------------------------------------------


async def test_a_finished_turn_is_scored_by_the_default_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = JudgeCalls()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Here is the summary."}]]))
    _use_judge(judge_model(passed=True, score=0.8, reason="addressed it", calls=calls))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        turn = await finished_turn(tmp_path, client, bot["id"], "summarise the meeting notes")
        await drain_online()
    assert turn["status"] == "done"
    (row,) = _online_runs(tmp_path)
    assert row["bot_id"] == bot["id"]
    assert row["status"] == "done"
    (score,) = scores(tmp_path, row["id"])
    assert score["turn_id"] == turn["id"]
    assert score["evaluator"] == "LLMJudge"
    assert score["passed"] == 1
    assert score["reason"] == "addressed it"
    prompt = calls.joined()
    assert DEFAULT_ONLINE_RUBRIC in prompt
    assert "summarise the meeting notes" in prompt, "the judge sees the request"
    assert "Here is the summary." in prompt, "the judge sees the reply"


async def test_bot_online_dataset_replaces_the_default_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = JudgeCalls()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "not finished yet"}]]))
    _use_judge(judge_model(calls=calls))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "live.yaml",
            "online: true\ncases:\n  - name: unused\n    inputs:\n      text: hi\n"
            "evaluators:\n  - Contains: done\n",
        )
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "offline_only.yaml",
            "cases:\n  - name: unused\n    inputs:\n      text: hi\n"
            "evaluators:\n  - Regex: '^never$'\n",
        )
        turn = await finished_turn(tmp_path, client, bot["id"], "finish the task")
        await drain_online()
    (row,) = _online_runs(tmp_path)
    found = scores(tmp_path, row["id"])
    assert [(item["evaluator"], item["passed"]) for item in found] == [("Contains", 0)]
    assert found[0]["turn_id"] == turn["id"]
    assert calls.prompts == [], "the default judge is not used when the bot names online evaluators"


async def test_hourly_cap_stops_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    _use_judge(judge_model())
    config = evals_toml(evals="sample_ratio = 1.0\nmax_online_per_hour = 2")
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        bot = await create_bot(client)
        for index in range(3):
            await finished_turn(tmp_path, client, bot["id"], f"task {index}")
            await drain_online()
    assert len(_online_runs(tmp_path)) == 2


@pytest.mark.parametrize(("days_ago", "expected_runs"), [(0, 1), (1, 2)])
async def test_daily_judge_budget_stops_scoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days_ago: int, expected_runs: int
) -> None:
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    _use_judge(judge_model())
    config = evals_toml(
        evals="sample_ratio = 1.0\nmax_online_per_hour = 100\nbudget_usd_per_day = 0.01"
    )
    async with evals_host(tmp_path, monkeypatch, config) as (_, client):
        bot = await create_bot(client)
        spent = insert_run(
            tmp_path,
            kind="online",
            suite="online",
            bot_id=bot["id"],
            # The budget is per UTC day: minutes ago can be yesterday just after midnight.
            started_at=datetime.now(UTC) - timedelta(days=days_ago),
        )
        insert_score(tmp_path, spent, evaluator="LLMJudge", cost_usd=0.02)
        await finished_turn(tmp_path, client, bot["id"], "do the thing")
        await drain_online()
    assert len(_online_runs(tmp_path)) == expected_runs


async def test_a_scorer_failure_never_affects_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Finished."}]]))
    _use_judge(judge_model(error=RuntimeError("judge exploded")))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        with loguru_warnings() as records:
            turn = await finished_turn(tmp_path, client, bot["id"], "finish up")
            await drain_online()
        replies = fetch_all(
            tmp_path,
            "SELECT parts FROM messages WHERE role = 'assistant' AND turn_id = ?",
            (turn["id"],),
        )
    assert turn["status"] == "done"
    assert replies and "Finished." in str(replies[0]["parts"])
    eval_warnings = [record for record in records if str(record["name"]).startswith("sevn.evals")]
    assert len(eval_warnings) == 1, "a scoring failure is logged once and dropped"
    assert all(item["passed"] != 1 for item in scores(tmp_path))


async def test_scoring_never_blocks_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Answer."}]]))
    _use_judge(judge_model(gate=held))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        try:
            turn = await asyncio.wait_for(
                finished_turn(tmp_path, client, bot["id"], "answer me"), timeout=15
            )
            assert turn["status"] == "done"
            jobs = fetch_all(tmp_path, "SELECT status FROM jobs")
            assert [item["status"] for item in jobs] == ["done"]
        finally:
            held.set()
        await drain_online()
    assert len(scores(tmp_path)) == 1


async def test_only_done_turns_are_sampled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai.models.function import FunctionModel

    async def fail(_messages: list[Any], _info: Any) -> Any:
        raise RuntimeError("model down")

    async def fail_stream(_messages: list[Any], _info: Any) -> Any:
        raise RuntimeError("model down")
        yield ""  # pragma: no cover

    install_agent(FunctionModel(fail, stream_function=fail_stream))
    _use_judge(judge_model())
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        turn = await finished_turn(tmp_path, client, bot["id"], "this will fail")
        await drain_online()
    assert turn["status"] == "failed"
    assert _online_runs(tmp_path) == []


async def test_offline_case_turns_are_not_sampled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.agents import run
    from sevn.evals.datasets import load_dataset

    path = write_dataset(
        tmp_path / "suite.yaml", "cases:\n  - name: one\n    inputs:\n      text: hi\n"
    )
    install_agent(agent_model({}))
    _use_judge(judge_model())
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        await asyncio.wait_for(run(load_dataset(path), bot["id"]), 60)
        await drain_online()
    assert [row["kind"] for row in runs(tmp_path)] == ["offline"]


async def test_online_scoring_reads_scrubbed_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from support.canary import canary

    calls = JudgeCalls()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Stored it."}]]))
    _use_judge(judge_model(calls=calls, reason=lambda prompt: f"judge saw: {prompt[-400:]}"))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        with canary() as probe:
            bot = await create_bot(client)
            await finished_turn(tmp_path, client, bot["id"], f"remember {probe.value} please")
            await drain_online()
            assert calls.prompts, "the turn was scored"
            assert probe.value not in calls.joined()
            assert all(probe.value not in str(item["reason"]) for item in scores(tmp_path))


# --- routing corrections ------------------------------------------------------------------


def _insert_decision(home: Path, decision_id: str) -> None:
    import sqlite3

    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(
            "INSERT INTO decision_log (id, point, input_hash, state_redacted, answers, "
            "confidences, path, outcome, corrected_to, created_at) VALUES "
            "(?, 'message.route', 'abc', ?, ?, '{}', 'jev', 'new_request', NULL, "
            "'2026-12-01 09:00:00')",
            (
                decision_id,
                json.dumps({"text": "put this on the invoice"}),
                json.dumps({"intent": "new_request", "target_agent_id": None}),
            ),
        )


async def test_mark_corrected_appends_a_labelled_routing_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.decisions.log import mark_corrected

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml())
    await upgrade_home(tmp_path)
    _insert_decision(tmp_path, "dec_first")
    _insert_decision(tmp_path, "dec_second")
    await mark_corrected("dec_first", "agt_target")
    await mark_corrected("dec_second", "agt_other")
    lines = corrections_file(tmp_path).read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines]
    assert [(item["decision_id"], item["corrected_to"]) for item in cases] == [
        ("dec_first", "agt_target"),
        ("dec_second", "agt_other"),
    ]
    assert {item["label"] for item in cases} == {"routing_error"}
    stored = fetch_all(tmp_path, "SELECT corrected_to FROM decision_log WHERE id = 'dec_first'")
    assert stored[0]["corrected_to"] == "agt_target"


@pytest.mark.parametrize(("on", "decision_id"), [(False, "dec_first"), (True, None)])
async def test_no_correction_case_while_off_or_without_a_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool, decision_id: str | None
) -> None:
    from sevn.decisions.log import mark_corrected

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml(on=on))
    await upgrade_home(tmp_path)
    _insert_decision(tmp_path, "dec_first")
    await mark_corrected(decision_id, "agt_target")
    assert not corrections_file(tmp_path).exists()
    if not on:
        stored = fetch_all(tmp_path, "SELECT corrected_to FROM decision_log")
        assert stored[0]["corrected_to"] == "agt_target", "the decision log is still corrected"


async def test_reroute_records_a_correction_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from support.chat import mint_id, ok, request

    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_, client):
        bot = await create_bot(client)
        target = await AgentService().spawn(bot_id=str(bot["id"]))
        await send(client, bot["id"], "put this on the invoice")
        rows = fetch_all(tmp_path, "SELECT id, parts FROM messages WHERE role = 'user'")
        message_id = next(str(row["id"]) for row in rows if "invoice" in str(row["parts"]))
        frame, _ = await request(
            client,
            "messages.reroute",
            {"message_id": message_id, "agent_id": target.id, "op_id": mint_id("op_")},
        )
        assert ok(frame)["agent_id"] == target.id
    lines = corrections_file(tmp_path).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["corrected_to"] for line in lines] == [target.id]


# --- W4.R additions -----------------------------------------------------------------------


async def test_online_score_carries_turn_trace_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Done."}]]))
    _use_judge(judge_model(passed=True))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        turn = await finished_turn(tmp_path, client, bot["id"], "check the trace")
        await drain_online()
    (job,) = fetch_all(tmp_path, "SELECT trace_parent FROM jobs WHERE id = ?", (turn["job_id"],))
    traceparent = str(job["trace_parent"])
    trace_id = traceparent.split("-")[1]
    assert len(trace_id) == 32
    assert int(trace_id, 16) != 0
    (row,) = _online_runs(tmp_path)
    (score,) = scores(tmp_path, row["id"])
    assert score["turn_id"] == turn["id"]
    assert score["trace_id"] == trace_id


async def test_record_correction_scrubs_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from sevn.decisions.log import mark_corrected
    from support.canary import canary

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml())
    await upgrade_home(tmp_path)
    with canary() as probe:
        _insert_decision(tmp_path, "dec_secret")
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute(
                "UPDATE decision_log SET state_redacted = ? WHERE id = 'dec_secret'",
                (json.dumps({"text": f"use {probe.value} for the invoice"}),),
            )
        await mark_corrected("dec_secret", "agt_target")
        text = corrections_file(tmp_path).read_text(encoding="utf-8")
        assert probe.value not in text
        (case,) = [json.loads(line) for line in text.splitlines()]
        assert case["decision_id"] == "dec_secret"
        assert case["corrected_to"] == "agt_target"
        assert case["point"] == "message.route"
        assert case["outcome"] == "new_request"
        assert case["label"] == "routing_error"
        assert "for the invoice" in str(case["state"]), "the state is kept, only scrubbed"
        probe.assert_absent(probe.value)


async def test_judge_model_setting_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sevn.evals.evaluators as evaluators
    from sevn.evals.evaluators import LLMJudge
    from support.evals import agent_ctx

    arm_configured(monkeypatch, tmp_path)
    write_config(tmp_path, evals_toml(evals='judge_model = "anthropic:claude-haiku-4-5"'))
    resolved: list[str] = []

    def fake_resolve(name: str) -> Any:
        resolved.append(name)
        return judge_model(passed=True)

    monkeypatch.setattr(evaluators, "resolve_model", fake_resolve)
    ctx = agent_ctx("Paris.", inputs={"text": "Capital of France?"})
    await LLMJudge(rubric="Is it correct?").evaluate_async(ctx)  # type: ignore[arg-type]
    assert resolved == ["anthropic:claude-haiku-4-5"], "[evals] judge_model picks the judge"
    await LLMJudge(rubric="Is it correct?", model="openai:gpt-5-mini").evaluate_async(ctx)  # type: ignore[arg-type]
    assert resolved[-1] == "openai:gpt-5-mini", "a dataset's LLMJudge.model wins"


# --- WV phase A fixes (d06b1b3) ------------------------------------------------------------


def _paid_then_broken_judge() -> Any:
    """A judge whose priced replies never parse, so ``LLMJudge`` raises after paying."""
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    async def respond(_messages: list[Any], _info: Any) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart(content="not a grade")],
            usage=RequestUsage(input_tokens=2000, output_tokens=300),
            model_name="claude-haiku-4-5",
            provider_name="anthropic",
        )

    return FunctionModel(respond, model_name="claude-haiku-4-5")


async def test_a_raising_online_judge_is_an_error_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4 online: the run still closes ``done``, with an error row and no failure."""
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Finished."}]]))
    _use_judge(judge_model(error=RuntimeError("judge exploded")))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        turn = await finished_turn(tmp_path, client, bot["id"], "finish up")
        await drain_online()
    (row,) = _online_runs(tmp_path)
    assert row["status"] == "done"
    assert (row["summary"]["errors"], row["summary"]["failed"]) == (1, 0)
    (score,) = scores(tmp_path, row["id"])
    assert score["turn_id"] == turn["id"]
    assert score["passed"] is None
    assert str(score["reason"]).startswith("evaluator error: ")
    assert "judge exploded" not in str(score["reason"])


async def test_a_paid_judge_call_is_kept_when_the_judge_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The judge's spend counts against the daily budget even when it then fails."""
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Finished."}]]))
    _use_judge(_paid_then_broken_judge())
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        await finished_turn(tmp_path, client, bot["id"], "finish up")
        await drain_online()
    (score,) = scores(tmp_path)
    assert score["passed"] is None
    assert str(score["reason"]).startswith("evaluator error: ")
    assert score["cost_usd"] is not None
    assert score["cost_usd"] > 0


async def test_drain_for_cancels_a_hanging_score_and_closes_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown waits a bounded time; a cancelled score leaves its run ``error``."""
    from sevn.evals import online

    held = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Answer."}]]))
    _use_judge(judge_model(gate=held))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        try:
            await finished_turn(tmp_path, client, bot["id"], "answer me")
            await poll_rows(
                tmp_path,
                "SELECT status FROM eval_runs WHERE kind = 'online'",
                (),
                lambda rows: [item["status"] for item in rows] == ["running"],
            )
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(online.drain_for(0.2), 10)
            assert loop.time() - started < 2
        finally:
            held.set()
        (row,) = _online_runs(tmp_path)
    assert row["status"] == "error"
    assert row["finished_at"] is not None


async def test_a_hanging_online_judge_is_an_error_and_frees_the_next_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-194e7f: the judge's time is bounded, so later turns are still scored."""
    from sevn.evals import online

    monkeypatch.setattr("sevn.evals.scoring.CHECK_TIMEOUT_S", 0.5)
    held = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Answer."}]]))
    _use_judge(judge_model(gate=held))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        await finished_turn(tmp_path, client, bot["id"], "answer me")
        await asyncio.wait_for(online.drain(), 10)
        _use_judge(judge_model())
        await finished_turn(tmp_path, client, bot["id"], "answer me again")
        await asyncio.wait_for(online.drain(), 10)
    first, second = _online_runs(tmp_path)
    assert (first["status"], first["summary"]["errors"]) == ("done", 1)
    (row,) = scores(tmp_path, first["id"])
    assert row["reason"] == "evaluator error: no result within 0.5s"
    assert second["summary"]["passed"] == 1


async def test_a_cancelled_online_run_keeps_no_passing_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-7d16f5: a check that passed before the cancel does not make the run a pass."""
    from sevn.evals import online

    held = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Answer."}]]))
    _use_judge(judge_model(gate=held))
    quiet = "sample_ratio = 0.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=quiet)) as (_, client):
        bot = await create_bot(client)
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "live.yaml",
            "online: true\ncases:\n  - name: unused\n    inputs:\n      text: hi\n"
            "evaluators:\n  - Contains: Answer\n  - LLMJudge: Is it right?\n",
        )
        turn = await finished_turn(tmp_path, client, bot["id"], "answer me")
        task = asyncio.create_task(online.score_turn(turn["id"]))
        await poll_rows(
            tmp_path,
            "SELECT status FROM eval_runs WHERE kind = 'online'",
            (),
            lambda rows: [item["status"] for item in rows] == ["running"],
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    (row,) = _online_runs(tmp_path)
    assert row["status"] == "error"
    assert [item["evaluator"] for item in scores(tmp_path, row["id"])] == ["Contains"]
    assert (row["summary"]["passed"], row["summary"]["failed"]) == (0, 1)
    assert row["summary"]["score"] is None


async def test_recovery_closes_an_online_run_a_killed_host_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-d405fe: an online run with no live runner is closed as ``error`` on startup."""
    import sqlite3

    from sevn.runtime.recovery import recover

    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL), worker=False) as (
        _,
        client,
    ):
        bot = await create_bot(client)
        run_id = insert_run(tmp_path, kind="online", bot_id=bot["id"], status="running")
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute("UPDATE eval_runs SET finished_at = NULL WHERE id = ?", (run_id,))
        await recover()
    (row,) = _online_runs(tmp_path)
    assert row["status"] == "error"
    assert row["finished_at"] is not None


async def test_recovery_leaves_a_live_online_run_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a judge is still working, a starting host must not close the online run."""
    from sevn.runtime.recovery import recover

    held = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Answer."}]]))
    _use_judge(judge_model(passed=True, gate=held))
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=_ALL)) as (_, client):
        bot = await create_bot(client)
        try:
            await finished_turn(tmp_path, client, bot["id"], "answer me")
            await poll_rows(
                tmp_path,
                "SELECT status FROM eval_runs WHERE kind = 'online'",
                (),
                lambda rows: [item["status"] for item in rows] == ["running"],
            )
            await recover()
            assert [row["status"] for row in _online_runs(tmp_path)] == ["running"]
        finally:
            held.set()
        await drain_online()
    (row,) = _online_runs(tmp_path)
    assert row["status"] == "done"


async def test_online_scoring_reads_tool_steps_of_a_cli_runtime_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-16771c: a CLI runtime keeps no model history; its ``turn.step`` events are the calls."""
    import sqlite3

    from sevn.evals import online

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Listed it."}]]))
    quiet = "sample_ratio = 0.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=quiet)) as (_, client):
        bot = await create_bot(client)
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "live.yaml",
            "online: true\ncases:\n  - name: unused\n    inputs:\n      text: hi\n"
            "evaluators:\n  - ToolCalled: Bash\n  - NoToolCalled\n",
        )
        turn = await finished_turn(tmp_path, client, bot["id"], "list the folder")
        # What a CLI runtime leaves behind: no model history, one step per tool action.
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute("UPDATE turns SET model_messages = NULL WHERE id = ?", (turn["id"],))
            db.execute(
                "INSERT INTO events (type, entity, payload, created_at) VALUES (?, ?, ?, ?)",
                (
                    "turn.step",
                    turn["id"],
                    json.dumps({"kind": "command", "tool": "Bash", "name": "ls"}),
                    "2026-12-18 09:00:00",
                ),
            )
        await online.score_turn(turn["id"])
    (row,) = _online_runs(tmp_path)
    verdicts = {item["evaluator"]: item["passed"] for item in scores(tmp_path, row["id"])}
    assert verdicts == {"ToolCalled": 1, "NoToolCalled": 0}, verdicts


def _set_turn(
    home: Path, turn_id: str, *, history: list[object], steps: list[dict[str, Any]]
) -> None:
    """Rewrite a finished turn's stored history and its ``turn.step`` events."""
    import sqlite3

    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(
            "UPDATE turns SET model_messages = ? WHERE id = ?", (json.dumps(history), turn_id)
        )
        db.execute("DELETE FROM events WHERE type = 'turn.step' AND entity = ?", (turn_id,))
        for step in steps:
            db.execute(
                "INSERT INTO events (type, entity, payload, created_at) VALUES (?, ?, ?, ?)",
                ("turn.step", turn_id, json.dumps(step), "2026-12-18 09:00:00"),
            )


async def _score_with(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    evaluators: str,
    *,
    history: list[object],
    steps: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    from sevn.evals import online

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Done."}]]))
    quiet = "sample_ratio = 0.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=quiet)) as (_, client):
        bot = await create_bot(client)
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "live.yaml",
            "online: true\ncases:\n  - name: unused\n    inputs:\n      text: hi\n"
            f"evaluators:\n{evaluators}",
        )
        turn = await finished_turn(tmp_path, client, bot["id"], "carry on")
        _set_turn(tmp_path, turn["id"], history=history, steps=steps)
        await online.score_turn(turn["id"])
    (row,) = _online_runs(tmp_path)
    return [(item["evaluator"], item["passed"]) for item in scores(tmp_path, row["id"])]


async def test_online_tool_checks_ignore_earlier_turns_in_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-223659: the stored history holds earlier turns' calls; only this turn's count."""
    earlier_call = {
        "kind": "response",
        "parts": [{"part_kind": "tool-call", "tool_name": "read_file", "args": {}}],
    }
    verdicts = await _score_with(
        tmp_path,
        monkeypatch,
        "  - NoToolCalled\n  - ToolCalled: read_file\n",
        history=[earlier_call],
        steps=[],
    )
    assert dict(verdicts) == {"NoToolCalled": 1, "ToolCalled": 0}, verdicts


async def test_a_turn_without_streaming_counts_only_its_own_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-72ec51 and MC-223659: the second turn's history holds the first turn's call."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from sevn.evals import online

    seen: list[int] = []

    def answer(messages: list[Any], _info: Any) -> ModelResponse:
        seen.append(len(messages))
        if len(seen) == 1:
            return ModelResponse(
                parts=[ToolCallPart("read_file", {"path": "a.txt"}, tool_call_id="call_1")]
            )
        return ModelResponse(parts=[TextPart("Done.")])

    install_agent(FunctionModel(answer))
    quiet = "sample_ratio = 0.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 100.0"
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=quiet)) as (_, client):
        bot = await create_bot(client)
        (Path(bot["workspace_path"]) / "a.txt").write_text("hi", encoding="utf-8")
        write_dataset(
            bot_datasets(tmp_path, bot["id"]) / "live.yaml",
            "online: true\ncases:\n  - name: unused\n    inputs:\n      text: hi\n"
            "evaluators:\n  - ToolCalled: read_file\n",
        )
        turns = [
            await finished_turn(tmp_path, client, bot["id"], text)
            for text in ("read the file", "carry on")
        ]
        for turn in turns:
            await online.score_turn(turn["id"])
    assert seen[-1] > 3, "the second turn was sent the first turn's messages"
    passed = [scores(tmp_path, row["id"])[0]["passed"] for row in _online_runs(tmp_path)]
    assert passed == [1, 0]


async def test_online_tool_checks_use_the_runtime_tool_names_and_skip_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-b69e92: steps keep the called tool's name; a delegate report is not a call."""
    steps = [
        {"kind": "file.read", "tool": "read_file", "name": "notes/a.txt"},
        {"kind": "file.saved", "tool": "edit_file", "name": "notes/a.txt"},
        {"kind": "subagent", "subagent_kind": "research", "task": "t", "result": "r"},
    ]
    verdicts = await _score_with(
        tmp_path,
        monkeypatch,
        "  - ToolCalled: read_file\n  - ToolCalled: edit_file\n"
        "  - ToolCalled: {name: tool, min: 0, max: 0}\n",
        history=[],
        steps=steps,
    )
    assert len(verdicts) == 3, verdicts
    assert all(passed == 1 for _name, passed in verdicts), verdicts


@pytest.mark.parametrize(
    ("tool", "args", "kind"),
    [
        ("read_file", {"path": "a.txt"}, "file.read"),
        ("Read", {"file_path": "/w/a.txt"}, "file.read"),
        ("Bash", {"command": "ls"}, "command"),
        ("commandExecution", {"command": "ls"}, "tool"),
        ("Fetch the page", {}, "tool"),
    ],
)
async def test_a_tool_step_records_the_called_tool_name(
    tool: str, args: dict[str, object], kind: str
) -> None:
    """MC-b69e92: Pydantic AI, Claude, Codex and ACP steps all keep the name they called."""
    from sevn.runtime.activity import record_action
    from sevn.runtime.events import RuntimeEvent

    emitted: list[dict[str, Any]] = []

    class _Hub:
        async def emit(self, _type: str, _entity: str, payload: dict[str, Any]) -> None:
            emitted.append(payload)

    started = RuntimeEvent(kind="tool_call_started", name=tool, args=args)
    finished = RuntimeEvent(kind="tool_call_finished", name=tool, text="ok")
    await record_action(_Hub(), "bot_x", "agt_x", "turn_x", finished, started)  # pyright: ignore[reportArgumentType]
    (payload,) = emitted
    assert payload["tool"] == tool
    assert payload["kind"] == kind


async def test_concurrent_online_scores_respect_the_daily_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-3bbf60: turns finishing together are not all admitted against the same spend."""
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage
    from sevn.evals import online

    released = asyncio.Event()

    async def slow_paid_grade(_messages: list[Any], _info: Any) -> ModelResponse:
        await released.wait()
        return ModelResponse(
            parts=[TextPart(content="not a grade")],
            usage=RequestUsage(input_tokens=2000, output_tokens=300),
            model_name="claude-haiku-4-5",
            provider_name="anthropic",
        )

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "Finished."}]]))
    _use_judge(FunctionModel(slow_paid_grade, model_name="claude-haiku-4-5"))
    # One judge call costs more than the whole day's budget.
    tight = "sample_ratio = 0.0\nmax_online_per_hour = 1000\nbudget_usd_per_day = 0.000001"
    async with evals_host(tmp_path, monkeypatch, evals_toml(evals=tight)) as (_, client):
        bot = await create_bot(client)
        first = await finished_turn(tmp_path, client, bot["id"], "first task")
        second = await finished_turn(tmp_path, client, bot["id"], "second task")
        scoring = asyncio.gather(online.score_turn(first["id"]), online.score_turn(second["id"]))
        await asyncio.sleep(0.3)
        released.set()
        await asyncio.wait_for(scoring, 30)
    assert len(_online_runs(tmp_path)) == 1, "the second turn must see the first judge's spend"
