"""Offline agent eval runner and CLI (plan 0095 D3, D8; convention 12).

Contract under test: ``sevn.evals.agents.run`` and the ``sevn evals run agents``,
``sevn evals list`` and ``sevn evals report`` commands. Every case runs on the
scripted ``FunctionModel`` from ``support.evals.agent_model``; no model is called.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes.models import TurnGate
from support.botcore import arm_configured
from support.chat import fetch_all
from support.evals import (
    agent_model,
    bot_datasets,
    clear_fakes,
    create_bot,
    create_bot_offline,
    evals_host,
    evals_toml,
    install_agent,
    reports_dir,
    runs,
    scores,
    work_dir,
    write_dataset,
)

_RUN_TIMEOUT_S = 60

_TWO_CASES = """\
cases:
  - name: says_done
    inputs:
      text: Reply done please
    evaluators:
      - Contains: done
  - name: says_nope
    inputs:
      text: Reply nope please
    evaluators:
      - Contains: done
"""

_TWO_REPLIES = {
    "Reply done please": [[{"kind": "text", "text": "All done."}]],
    "Reply nope please": [[{"kind": "text", "text": "nope"}]],
}


@pytest.fixture(autouse=True)
def _fakes() -> Iterator[None]:
    try:
        yield
    finally:
        clear_fakes()


async def _run(dataset_path: Path, bot_id: str, **kwargs: Any) -> Any:
    from sevn.evals.agents import run
    from sevn.evals.datasets import load_dataset

    return await asyncio.wait_for(run(load_dataset(dataset_path), bot_id, **kwargs), _RUN_TIMEOUT_S)


async def _until_active(gate: TurnGate, task: asyncio.Task[Any], count: int) -> None:
    """Wait until ``count`` model calls are inside ``gate``; surface the run's error early."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 20
    while gate.active < count:
        if task.done():
            await task
            raise AssertionError(f"the run ended before {count} cases were running")
        if loop.time() > deadline:
            raise AssertionError(f"only {gate.active} of {count} cases started")
        await asyncio.sleep(0.02)


def _cases(n: int, *, prefix: str = "case") -> str:
    lines = ["cases:"]
    for index in range(n):
        lines += [
            f"  - name: {prefix}_{index}",
            "    inputs:",
            f"      text: Task number {index}",
        ]
    return "\n".join(lines) + "\n"


# --- runner ---------------------------------------------------------------------------


async def test_two_case_dataset_writes_a_run_scores_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_dataset(tmp_path / "suites" / "two_cases.yaml", _TWO_CASES)
    install_agent(agent_model(_TWO_REPLIES))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"])
    assert result.failed == 1
    (row,) = runs(tmp_path)
    assert row["id"] == result.run_id
    assert row["kind"] == "offline"
    assert row["suite"] == "two_cases"
    assert row["bot_id"] == bot["id"]
    assert row["runtime"] == "pydantic_ai"
    assert row["status"] == "done"
    assert row["finished_at"] is not None
    assert row["summary"]["cases"] == 2
    assert row["summary"]["passed"] == 1
    assert row["summary"]["failed"] == 1
    assert row["summary"]["score"] == pytest.approx(0.5)
    found = {item["case"]: item for item in scores(tmp_path, result.run_id)}
    assert set(found) == {"says_done", "says_nope"}
    assert found["says_done"]["evaluator"] == "Contains"
    assert found["says_done"]["passed"] == 1
    assert found["says_nope"]["passed"] == 0
    assert found["says_nope"]["reason"]
    turn_ids = [found[name]["turn_id"] for name in ("says_done", "says_nope")]
    assert all(turn_ids)
    turns = {
        item["id"]: dict(item)
        for item in fetch_all(tmp_path, "SELECT id, agent_id, status FROM turns")
    }
    assert {turns[turn_id]["status"] for turn_id in turn_ids} == {"done"}
    agents = {turns[turn_id]["agent_id"] for turn_id in turn_ids}
    assert len(agents) == 2, "each case runs on its own throwaway agent"
    for agent_id in agents:
        owner = fetch_all(tmp_path, "SELECT bot_id FROM agents WHERE id = ?", (agent_id,))
        assert owner[0]["bot_id"] == bot["id"]
    assert (reports_dir(tmp_path) / f"{result.run_id}.json").is_file()
    assert (reports_dir(tmp_path) / f"{result.run_id}.md").is_file()


async def test_setup_files_exist_before_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = """\
cases:
  - name: reads_notes
    inputs:
      text: Read the notes
      setup:
        files:
          notes/todo.txt: buy milk
          top.md: "# title"
"""
    path = write_dataset(tmp_path / "setup.yaml", text)
    seen: list[dict[str, str]] = []

    def look(_prompt: str) -> None:
        found: dict[str, str] = {}
        for name in ("notes/todo.txt", "top.md"):
            matches = sorted(work_dir(tmp_path).glob(f"*/reads_notes/{name}"))
            found[name] = matches[0].read_text(encoding="utf-8") if matches else ""
        seen.append(found)

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "read"}]], on_call=look))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        await _run(path, bot["id"])
    assert seen, "the case's agent ran"
    assert seen[0] == {"notes/todo.txt": "buy milk", "top.md": "# title"}


async def test_approvals_are_denied_unless_the_case_allows_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = """\
cases:
  - name: allowed
    inputs:
      text: Run the allowed command
      allow_tools: [shell]
    evaluators:
      - FileExists: approved.txt
  - name: denied
    inputs:
      text: Run the denied command
    evaluators:
      - FileExists: denied.txt
"""
    path = write_dataset(tmp_path / "approvals.yaml", text)
    install_agent(
        agent_model(
            {
                "Run the allowed command": [
                    [{"kind": "tool", "name": "shell", "args": {"command": "touch approved.txt"}}],
                    [{"kind": "text", "text": "ran it"}],
                ],
                "Run the denied command": [
                    [{"kind": "tool", "name": "shell", "args": {"command": "touch denied.txt"}}],
                    [{"kind": "text", "text": "it was denied"}],
                ],
            }
        )
    )
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client, access="full", approval_policy="ask")
        result = await _run(path, bot["id"], keep=True)
    found = {item["case"]: item for item in scores(tmp_path, result.run_id)}
    assert found["allowed"]["passed"] == 1
    assert found["denied"]["passed"] == 0
    assert not list(work_dir(tmp_path).rglob("denied.txt")), "a denied tool never ran"
    waiting = fetch_all(
        tmp_path, "SELECT id FROM pending_requests WHERE kind = 'approval' AND status = 'waiting'"
    )
    assert waiting == [], "the runner answers every approval; none is left for the owner"


async def test_concurrency_defaults_to_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_dataset(tmp_path / "three.yaml", _cases(3))
    gate = TurnGate()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]], gate=gate))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        task = asyncio.create_task(_run(path, bot["id"]))
        try:
            await _until_active(gate, task, 2)
            await asyncio.sleep(0.4)
            assert gate.max_active == 2
        finally:
            gate.release_all.set()
        result = await task
    assert result.failed == 0
    assert len(runs(tmp_path)) == 1


async def test_concurrency_never_exceeds_the_bot_parallel_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_dataset(tmp_path / "three.yaml", _cases(3))
    gate = TurnGate()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]], gate=gate))
    config = evals_toml(extra="[bots]\nmax_parallel_agents = 1\n")
    async with evals_host(tmp_path, monkeypatch, config) as (_host, client):
        bot = await create_bot(client)
        task = asyncio.create_task(_run(path, bot["id"], concurrency=4))
        try:
            await _until_active(gate, task, 1)
            await asyncio.sleep(0.6)
            assert gate.max_active == 1
        finally:
            gate.release_all.set()
        await task
    (row,) = runs(tmp_path)
    assert row["summary"]["cases"] == 3


@pytest.mark.parametrize("concurrency", [0, 5])
async def test_concurrency_outside_one_to_four_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    from sevn.evals.errors import EvalsError

    path = write_dataset(tmp_path / "one.yaml", _cases(1))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        with pytest.raises(EvalsError, match="concurrency"):
            await _run(path, bot["id"], concurrency=concurrency)
    assert runs(tmp_path) == []


@pytest.mark.parametrize("keep", [False, True])
async def test_workspaces_are_removed_unless_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep: bool
) -> None:
    path = write_dataset(tmp_path / "two.yaml", _cases(2, prefix="ws"))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"], keep=keep)
    folder = work_dir(tmp_path) / result.run_id
    if keep:
        assert sorted(item.name for item in folder.iterdir()) == ["ws_0", "ws_1"]
    else:
        assert not folder.exists()


async def test_a_case_over_its_timeout_fails_and_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = """\
cases:
  - name: slow
    inputs:
      text: Take forever
    metadata:
      timeout_s: 1
    evaluators:
      - Contains: done
"""
    path = write_dataset(tmp_path / "slow.yaml", text)
    never = asyncio.Event()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "done"}]], pause=never))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        started = asyncio.get_running_loop().time()
        result = await _run(path, bot["id"])
        elapsed = asyncio.get_running_loop().time() - started
        never.set()
    assert elapsed < 20
    assert result.failed == 1
    (row,) = scores(tmp_path, result.run_id)
    assert row["case"] == "slow"
    assert row["evaluator"] == "timeout"
    assert row["passed"] == 0
    turns = fetch_all(tmp_path, "SELECT status FROM turns")
    assert all(item["status"] != "running" for item in turns)


async def test_runtime_and_model_overrides_apply_to_the_case_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_dataset(tmp_path / "one.yaml", _cases(1))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        await _run(path, bot["id"], runtime="pydantic_ai", model="anthropic:claude-haiku-4-5")
    (row,) = runs(tmp_path)
    assert row["runtime"] == "pydantic_ai"
    assert row["model"] == "anthropic:claude-haiku-4-5"
    turns = fetch_all(tmp_path, "SELECT model FROM turns")
    assert [item["model"] for item in turns] == ["anthropic:claude-haiku-4-5"]


async def test_each_case_turn_is_a_normal_traced_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    from support.spans import finished, named

    path = write_dataset(tmp_path / "two.yaml", _cases(2))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        await _run(path, bot["id"])
    turn_spans = named(finished(span_exporter), "turn")
    assert len(turn_spans) == 2
    jobs = fetch_all(tmp_path, "SELECT trace_parent FROM jobs")
    assert all(item["trace_parent"] for item in jobs)


# --- CLI -------------------------------------------------------------------------------


def _cli(*args: str) -> Any:
    from sevn.cli import app
    from typer.testing import CliRunner

    return CliRunner().invoke(app, list(args))


def _cli_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, on: bool = True) -> str:
    arm_configured(monkeypatch, tmp_path, '[secrets]\nbackend = "age-file"\n' + evals_toml(on=on))
    return asyncio.run(create_bot_offline(tmp_path))


@pytest.mark.parametrize(("reply", "code"), [("All done.", 0), ("nope", 1)])
def test_cli_run_agents_exits_non_zero_when_a_case_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str, code: int
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    write_dataset(
        bot_datasets(tmp_path, bot_id) / "smoke.yaml",
        "cases:\n  - name: says_done\n    inputs:\n      text: Reply please\n"
        "    evaluators:\n      - Contains: done\n",
    )
    install_agent(agent_model({}, default=[[{"kind": "text", "text": reply}]]))
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "smoke")
    assert result.exit_code == code, result.output
    (row,) = runs(tmp_path)
    assert row["suite"] == "smoke"
    assert "says_done" in result.stdout
    report = reports_dir(tmp_path) / f"{row['id']}.md"
    assert report.is_file()
    assert str(report) in result.stdout or f"{row['id']}.md" in result.stdout


def test_cli_run_agents_does_nothing_while_evals_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch, on=False)
    write_dataset(
        bot_datasets(tmp_path, bot_id) / "smoke.yaml",
        "cases:\n  - name: one\n    inputs:\n      text: hi\n",
    )
    install_agent(agent_model({}))
    result = _cli("evals", "run", "agents", "--bot", bot_id)
    assert result.exit_code == 0, result.output
    assert "evals disabled" in result.stdout
    assert runs(tmp_path) == []
    assert not work_dir(tmp_path).exists()


@pytest.mark.parametrize(("value", "bound"), [("0", "1"), ("5", "4")])
def test_cli_concurrency_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, bound: str
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--concurrency", value)
    assert result.exit_code == 2, result.output
    assert "concurrency" in result.output.lower(), "the usage error is about the bound"
    # Typer reports the violated limit and may style the error with ANSI colors.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert re.search(rf"\b{bound}\b", plain), plain
    assert runs(tmp_path) == []


def test_cli_unknown_suite_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "no_such_suite")
    assert result.exit_code == 2, result.output
    assert "no_such_suite" in result.output
    assert runs(tmp_path) == []


def test_cli_unknown_bot_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", "bot_missing")
    assert result.exit_code != 0
    assert "bot_missing" in result.output
    assert runs(tmp_path) == []


def test_cli_list_shows_datasets_with_their_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    write_dataset(
        bot_datasets(tmp_path, bot_id) / "inbox.yaml",
        "cases:\n  - name: one\n    inputs:\n      text: hi\n",
    )
    result = _cli("evals", "list")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert any("inbox" in line and f"bot:{bot_id}" in line for line in lines), result.stdout
    assert any("bundled" in line for line in lines), result.stdout


def test_cli_report_prints_one_run_or_the_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    write_dataset(
        bot_datasets(tmp_path, bot_id) / "smoke.yaml",
        "cases:\n  - name: reported_case\n    inputs:\n      text: hi\n"
        "    evaluators:\n      - Contains: ok\n",
    )
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    first = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "smoke")
    assert first.exit_code == 0, first.output
    (row,) = runs(tmp_path)
    by_id = _cli("evals", "report", str(row["id"]))
    assert by_id.exit_code == 0, by_id.output
    assert "reported_case" in by_id.stdout
    latest = _cli("evals", "report")
    assert latest.exit_code == 0, latest.output
    assert "reported_case" in latest.stdout
    missing = _cli("evals", "report", "evr_missing")
    assert missing.exit_code == 1
    assert "unknown eval run" in missing.output


def test_cli_report_json_matches_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    write_dataset(
        bot_datasets(tmp_path, bot_id) / "smoke.yaml",
        "cases:\n  - name: c1\n    inputs:\n      text: hi\n"
        "    evaluators:\n      - Contains: ok\n",
    )
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "smoke")
    assert result.exit_code == 0, result.output
    (row,) = runs(tmp_path)
    body = json.loads((reports_dir(tmp_path) / f"{row['id']}.json").read_text(encoding="utf-8"))
    assert body["run_id"] == row["id"]
    assert body["kind"] == "offline"
    assert [(item["case"], item["evaluator"], item["passed"]) for item in body["scores"]] == [
        ("c1", "Contains", True)
    ]


# --- convention 12: eval jobs stay on the runner's worker (fix 1485b00) -----------------


async def _stage_job(bot_id: str, *, origin: str, status: str = "queued") -> tuple[str, str, str]:
    """Stage a fresh agent with one job of ``origin``. Returns ``(agent_id, thread_id, job_id)``."""
    from sevn.domain.agents import AgentService
    from sevn.domain.ids import new_id
    from sevn.domain.session import open_session
    from sevn.store.db import utcnow
    from sevn.store.models import Bot as BotRow
    from sevn.store.models import Job as JobRow

    job_id = new_id("job_")
    async with open_session() as session:
        bot = await session.get(BotRow, bot_id)
        assert bot is not None
        agent = await AgentService().stage_spawn(
            session, bot, origin_job_id=job_id, title=f"{origin} case", summary=""
        )
        now = utcnow()
        session.add(
            JobRow(
                id=job_id,
                origin=origin,
                status=status,
                agent_id=agent.id,
                to_bot_id=bot_id,
                text=f"{origin} task",
                attachments=[],
                expects_reply=True,
                hop=0,
                created_at=now,
                started_at=now if status == "started" else None,
            )
        )
        await session.commit()
    return agent.id, agent.thread_id, job_id


def _job_status(home: Path, job_id: str) -> str:
    return str(fetch_all(home, "SELECT status FROM jobs WHERE id = ?", (job_id,))[0]["status"])


def _turns_of(home: Path, job_id: str) -> list[dict[str, Any]]:
    rows = fetch_all(home, "SELECT id, status FROM turns WHERE job_ids LIKE ?", (f"%{job_id}%",))
    return [dict(row) for row in rows]


async def test_worker_never_claims_an_unpinned_eval_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import queued_agent_ids
    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.runtime.worker import current
    from support.chat import poll_rows
    from support.evals import send

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        agent_id, _thread, job_id = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        worker = current()
        assert worker is not None
        # The agent's own pump: the next-job query must skip an eval job it did not pin.
        worker.kick(agent_id)
        await worker.settle(agent_id)
        await asyncio.sleep(0.3)
        assert _job_status(tmp_path, job_id) == "queued"
        assert _turns_of(tmp_path, job_id) == []
        # A slot freed on the same bot: the wake-up must not claim it either.
        sent = await send(client, bot["id"], "an ordinary message")
        await poll_rows(
            tmp_path,
            "SELECT status FROM jobs WHERE id = ?",
            (sent["job_id"],),
            lambda rows: bool(rows) and rows[0]["status"] == "done",
        )
        await asyncio.sleep(0.3)
        assert _job_status(tmp_path, job_id) == "queued"
        assert _turns_of(tmp_path, job_id) == []
        # The slot wake-up's candidate list leaves out eval agents the worker did not pin.
        assert agent_id not in await queued_agent_ids(bot["id"])
        assert agent_id in await queued_agent_ids(bot["id"], eval_agents={agent_id})
        # Once this worker pins the agent, the job is its to run.
        worker.pin(agent_id, runtime=None, model=None)
        try:
            worker.kick(agent_id)
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id = ?",
                (job_id,),
                lambda rows: bool(rows) and rows[0]["status"] == "done",
            )
        finally:
            worker.unpin(agent_id)
    assert [turn["status"] for turn in _turns_of(tmp_path, job_id)] == ["done"]


async def test_startup_cancels_orphaned_eval_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.runtime.recovery import recover
    from support.chat import insert_turn, mint_id

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        queued_agent, _t1, queued_job = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        started_agent, thread_id, started_job = await _stage_job(
            bot["id"], origin=EVAL_ORIGIN, status="started"
        )
        turn_id = await insert_turn(
            tmp_path,
            agent_id=started_agent,
            thread_id=thread_id,
            job_id=started_job,
            status="waiting",
        )
        pending_id = mint_id("pend_")
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute(
                "INSERT INTO pending_requests (id, turn_id, agent_id, kind, tool_call_id, payload, "
                "answer, status, created_at, resolved_at) VALUES "
                "(?, ?, ?, 'approval', 'call_1', '{}', NULL, 'waiting', ?, NULL)",
                (pending_id, turn_id, started_agent, "2026-12-15 09:00:00.000000"),
            )
        chat_agent, _t3, chat_job = await _stage_job(bot["id"], origin="user")
        found = await recover()
    assert _job_status(tmp_path, queued_job) == "cancelled"
    assert _job_status(tmp_path, started_job) == "cancelled"
    turns = fetch_all(tmp_path, "SELECT status FROM turns WHERE id = ?", (turn_id,))
    assert turns[0]["status"] == "cancelled"
    pendings = fetch_all(
        tmp_path, "SELECT status FROM pending_requests WHERE id = ?", (pending_id,)
    )
    assert pendings[0]["status"] == "cancelled"
    agents = {
        row["id"]: row["status"] for row in fetch_all(tmp_path, "SELECT id, status FROM agents")
    }
    assert agents[queued_agent] == "done"
    assert agents[started_agent] == "done"
    assert queued_agent not in found.kick
    assert started_agent not in found.kick
    assert _job_status(tmp_path, chat_job) == "queued"
    assert chat_agent in found.kick


async def test_an_interrupted_run_leaves_no_open_eval_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.jobs import EVAL_ORIGIN

    path = write_dataset(tmp_path / "two.yaml", _cases(2))
    gate = TurnGate()
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]], gate=gate))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        task = asyncio.create_task(_run(path, bot["id"], concurrency=1))
        try:
            await _until_active(gate, task, 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # The case's turn is still blocked in the model: only the runner's own
            # clean-up can have closed its job.
            await asyncio.sleep(0.3)
            open_jobs = fetch_all(
                tmp_path,
                "SELECT id, status FROM jobs WHERE origin = ? AND status IN ('queued', 'started')",
                (EVAL_ORIGIN,),
            )
        finally:
            gate.release_all.set()
    assert open_jobs == []
    assert fetch_all(tmp_path, "SELECT id FROM jobs WHERE origin = ?", (EVAL_ORIGIN,)), (
        "the case's job was queued before the interrupt"
    )
    (row,) = runs(tmp_path)
    assert row["status"] == "error"


# --- WV phase A fixes (d06b1b3) ------------------------------------------------------------


def _waiting_approval(home: Path, turn_id: str, agent_id: str, tool: str) -> str:
    import sqlite3

    from support.chat import mint_id

    pending_id = mint_id("pend_")
    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(
            "INSERT INTO pending_requests (id, turn_id, agent_id, kind, tool_call_id, payload, "
            "answer, status, created_at, resolved_at) VALUES "
            "(?, ?, ?, 'approval', ?, ?, NULL, 'waiting', ?, NULL)",
            (
                pending_id,
                turn_id,
                agent_id,
                mint_id("call_"),
                json.dumps({"name": tool, "args": {}}),
                "2026-12-18 09:00:00.000000",
            ),
        )
    return pending_id


def _pending_status(home: Path, pending_id: str) -> str:
    rows = fetch_all(home, "SELECT status FROM pending_requests WHERE id = ?", (pending_id,))
    return str(rows[0]["status"])


def _set_job_status(home: Path, job_id: str, status: str) -> None:
    import sqlite3

    with sqlite3.connect(home / "sevn.db") as db:
        db.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))


def _stage_second_job(home: Path, agent_id: str, bot_id: str, *, origin: str) -> str:
    import sqlite3

    from support.chat import mint_id

    job_id = mint_id("job_")
    with sqlite3.connect(home / "sevn.db") as db:
        db.execute(
            "INSERT INTO jobs (id, to_bot_id, agent_id, origin, text, attachments, "
            "expects_reply, hop, status, created_at) VALUES (?, ?, ?, ?, 'later', '[]', 1, 0, "
            "'queued', '2026-12-18 09:00:01.000000')",
            (job_id, bot_id, agent_id, origin),
        )
    return job_id


async def test_the_runner_answers_only_its_own_case_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2a: a user message routed to a case agent keeps its approval for the owner."""
    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.evals.agents import _until_ended
    from support.chat import insert_turn

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (host, client):
        bot = await create_bot(client)
        agent_id, thread_id, case_job = await _stage_job(
            bot["id"], origin=EVAL_ORIGIN, status="started"
        )
        user_job = _stage_second_job(tmp_path, agent_id, bot["id"], origin="user")
        case_turn = await insert_turn(
            tmp_path, agent_id=agent_id, thread_id=thread_id, job_id=case_job, status="waiting"
        )
        user_turn = await insert_turn(
            tmp_path, agent_id=agent_id, thread_id=thread_id, job_id=user_job, status="waiting"
        )
        case_pending = _waiting_approval(tmp_path, case_turn, agent_id, "shell")
        user_pending = _waiting_approval(tmp_path, user_turn, agent_id, "shell")
        _set_job_status(tmp_path, case_job, "done")
        await asyncio.wait_for(_until_ended(host.hub, case_job, agent_id, frozenset({"shell"})), 10)
    assert _pending_status(tmp_path, case_pending) != "waiting"
    assert _pending_status(tmp_path, user_pending) == "waiting", "another job's approval waits"


async def test_next_queued_splits_eval_jobs_by_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2b: a pinned lane takes only eval jobs; an unpinned lane never takes one."""
    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.runtime.worker import _next_queued

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        mixed, _t1, eval_job = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        user_job = _stage_second_job(tmp_path, mixed, bot["id"], origin="user")
        user_only, _t2, only_user_job = await _stage_job(bot["id"], origin="user")
        eval_only, _t3, _only_eval_job = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        assert await _next_queued(mixed, evals=True) == eval_job
        assert await _next_queued(mixed, evals=False) == user_job
        assert await _next_queued(user_only, evals=True) is None
        assert await _next_queued(user_only, evals=False) == only_user_job
        assert await _next_queued(eval_only, evals=False) is None


async def test_a_pinned_worker_leaves_a_user_job_of_its_agent_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2b end to end: the user's message runs only once the agent is unpinned."""
    from sevn.runtime.worker import current
    from support.chat import poll_rows

    install_agent(agent_model({}, default=[[{"kind": "text", "text": "ok"}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        agent_id, _thread, user_job = await _stage_job(bot["id"], origin="user")
        worker = current()
        assert worker is not None
        worker.pin(agent_id, runtime=None, model=None)
        try:
            worker.kick(agent_id)
            await worker.settle(agent_id)
            await asyncio.sleep(0.3)
            assert _job_status(tmp_path, user_job) == "queued"
            assert _turns_of(tmp_path, user_job) == []
        finally:
            worker.unpin(agent_id)
        worker.kick(agent_id)
        await poll_rows(
            tmp_path,
            "SELECT status FROM jobs WHERE id = ?",
            (user_job,),
            lambda rows: bool(rows) and rows[0]["status"] == "done",
        )


_HOLDER = """import sys
from sevn.evals.runlock import hold, note_job
run_id, job_id = sys.argv[1], sys.argv[2]
with hold(run_id):
    note_job(run_id, job_id)
    print("ready", flush=True)
    sys.stdin.read()
"""


def _running_run(home: Path, bot_id: str) -> str:
    """An offline run still ``running``, with no ``finished_at``."""
    import sqlite3

    from support.evals import insert_run

    run_id = insert_run(home, kind="offline", bot_id=bot_id, status="running")
    with sqlite3.connect(home / "sevn.db") as db:
        db.execute("UPDATE eval_runs SET finished_at = NULL WHERE id = ?", (run_id,))
    return run_id


def _run_status(home: Path, run_id: str) -> tuple[str, object]:
    (row,) = fetch_all(home, "SELECT status, finished_at FROM eval_runs WHERE id = ?", (run_id,))
    return str(row["status"]), row["finished_at"]


@pytest.mark.parametrize("ending", ["exits", "is_killed"])
async def test_recovery_leaves_a_live_runner_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """F3: a run lock held by another process keeps its run and jobs; a dead one does not."""
    import sys

    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.runtime.recovery import recover

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        run_id = _running_run(tmp_path, bot["id"])
        _agent, _thread, job_id = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        holder = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _HOLDER,
            run_id,
            job_id,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert holder.stdout is not None
            assert await asyncio.wait_for(holder.stdout.readline(), 30) == b"ready\n"
            await recover()
            assert _job_status(tmp_path, job_id) == "queued", "a live runner keeps its job"
            assert _run_status(tmp_path, run_id) == ("running", None)
        finally:
            if ending == "exits":
                assert holder.stdin is not None
                holder.stdin.close()
            else:
                holder.kill()
            await asyncio.wait_for(holder.wait(), 10)
        await recover()
    assert _job_status(tmp_path, job_id) == "cancelled"
    status, finished_at = _run_status(tmp_path, run_id)
    assert status == "error"
    assert finished_at is not None


async def test_a_run_folder_without_a_lock_file_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.runtime.recovery import recover

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        run_id = _running_run(tmp_path, bot["id"])
        _agent, _thread, job_id = await _stage_job(bot["id"], origin=EVAL_ORIGIN)
        listed = tmp_path / "evals" / "runs" / run_id / "jobs"
        listed.mkdir(parents=True)
        (listed / job_id).touch()
        await recover()
    assert _job_status(tmp_path, job_id) == "cancelled"
    assert _run_status(tmp_path, run_id)[0] == "error"


def _jev_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    from fakes.fake_judge_jev import install

    bin_dir = tmp_path / "bin"
    install(bin_dir, **kwargs)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


_JEV_CASE = (
    "  - name: judged\n    inputs:\n      text: Reply please\n"
    "    evaluators:\n      - Contains: done\n"
    "      - JevJudge:\n          rubric: Is it right?\n"
)
_FAILING_CASE = (
    "  - name: says_nope\n    inputs:\n      text: Say nope\n"
    "    evaluators:\n      - Contains: done\n"
)
_JEV_ERROR = "judge-jev error: no verdict (exit 10)"


async def test_a_judge_jev_without_a_verdict_is_an_error_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: an operational judge error is neither a pass nor a fail."""
    path = write_dataset(tmp_path / "jev.yaml", "cases:\n" + _JEV_CASE)
    _jev_on_path(tmp_path, monkeypatch, verdict="", code=10)
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "All done."}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"])
    found = {row["evaluator"]: row for row in scores(tmp_path, result.run_id)}
    jev = found["JevJudge"]
    assert jev["passed"] is None
    assert jev["score"] is None
    assert jev["reason"] == _JEV_ERROR
    assert found["Contains"]["passed"] == 1
    (row,) = runs(tmp_path)
    assert row["summary"]["errors"] == 1
    assert row["summary"]["failed"] == 0
    assert row["summary"]["passed"] == 0
    assert (result.failed, result.errors) == (0, 1)


@pytest.mark.parametrize(("with_failure", "code"), [(False, 2), (True, 1)])
def test_cli_exit_code_tells_errors_from_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_failure: bool, code: int
) -> None:
    """F4: exit 2 when only an evaluator errored, 1 when a check really failed."""
    bot_id = _cli_home(tmp_path, monkeypatch)
    text = "cases:\n" + _JEV_CASE + (_FAILING_CASE if with_failure else "")
    write_dataset(bot_datasets(tmp_path, bot_id) / "smoke.yaml", text)
    _jev_on_path(tmp_path, monkeypatch, verdict="", code=10)
    install_agent(
        agent_model(
            {"Say nope": [[{"kind": "text", "text": "nope"}]]},
            default=[[{"kind": "text", "text": "All done."}]],
        )
    )
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "smoke")
    assert result.exit_code == code, result.output
    (row,) = runs(tmp_path)
    assert row["summary"]["errors"] == 1
    assert row["summary"]["failed"] == (1 if with_failure else 0)


async def test_a_raising_llm_judge_is_an_error_row_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.evaluators import use_judge_model
    from support.evals import judge_model

    path = write_dataset(
        tmp_path / "judged.yaml",
        "cases:\n  - name: judged\n    inputs:\n      text: Reply please\n"
        "    evaluators:\n      - LLMJudge:\n          rubric: Is it right?\n",
    )
    use_judge_model(judge_model(error=RuntimeError("judge exploded")))
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "All done."}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"])
    (score,) = scores(tmp_path, result.run_id)
    assert score["passed"] is None
    assert score["score"] is None
    assert str(score["reason"]).startswith("evaluator error: ")
    assert "judge exploded" not in str(score["reason"])
    (row,) = runs(tmp_path)
    assert (row["summary"]["errors"], row["summary"]["failed"]) == (1, 0)


_SKIPPED_CASE = (
    "  - name: unjudged\n    inputs:\n      text: Reply please\n"
    "    evaluators:\n      - JevJudge:\n          rubric: Is it right?\n"
)
_PASSING_CASE = (
    "  - name: says_done\n    inputs:\n      text: Say done\n"
    "    evaluators:\n      - Contains: done\n"
    "      - JevJudge:\n          rubric: Is it right?\n"
)


@pytest.mark.parametrize(
    ("cases", "code", "counts"),
    [
        (_SKIPPED_CASE, 2, {"passed": 0, "failed": 0, "errors": 0, "skipped": 1}),
        (_PASSING_CASE, 0, {"passed": 1, "failed": 0, "errors": 0, "skipped": 0}),
        (_SKIPPED_CASE + _PASSING_CASE, 2, {"passed": 1, "failed": 0, "errors": 0, "skipped": 1}),
        (_SKIPPED_CASE + _FAILING_CASE, 1, {"passed": 0, "failed": 1, "errors": 0, "skipped": 1}),
    ],
    ids=["skipped", "passed", "skipped-and-passed", "skipped-and-failed"],
)
def test_a_case_whose_every_check_was_skipped_does_not_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases: str,
    code: int,
    counts: dict[str, int],
) -> None:
    """MC-4eab77: without ``judge-jev`` no check ran, so the case proves nothing."""
    monkeypatch.setattr("sevn.evals.judge._binary", lambda: None)
    bot_id = _cli_home(tmp_path, monkeypatch)
    write_dataset(bot_datasets(tmp_path, bot_id) / "smoke.yaml", "cases:\n" + cases)
    install_agent(
        agent_model(
            {"Say nope": [[{"kind": "text", "text": "nope"}]]},
            default=[[{"kind": "text", "text": "All done."}]],
        )
    )
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "smoke")
    (row,) = runs(tmp_path)
    assert {key: row["summary"].get(key) for key in counts} == counts
    assert result.exit_code == code, result.output
    assert f"{counts['passed']}/{sum(counts.values())} cases passed" in result.output
    assert ("1 skipped" in result.output) is (counts["skipped"] == 1)
    report = _cli("evals", "report")
    assert f"skipped: {counts['skipped']}" in report.output


async def test_tool_checks_see_tools_of_a_model_that_does_not_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-72ec51: the non-streaming Pydantic AI path records its tool calls too."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    def answer(messages: list[Any], _info: Any) -> ModelResponse:
        if any(isinstance(message, ModelResponse) for message in messages):
            return ModelResponse(parts=[TextPart("It says hi.")])
        return ModelResponse(
            parts=[ToolCallPart("read_file", {"path": "note.txt"}, tool_call_id="call_1")]
        )

    path = write_dataset(
        tmp_path / "tools.yaml",
        "cases:\n  - name: reads\n    inputs:\n      text: Read the note\n"
        "      setup:\n        files:\n          note.txt: hi\n"
        "    evaluators:\n      - ToolCalled: read_file\n      - NoToolCalled: read_file\n",
    )
    install_agent(FunctionModel(answer))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"])
    found = {row["evaluator"]: row["passed"] for row in scores(tmp_path, result.run_id)}
    assert found == {"ToolCalled": 1, "NoToolCalled": 0}
    steps = fetch_all(tmp_path, "SELECT payload FROM events WHERE type = 'turn.step'")
    assert len(steps) == 1, "one call is one step"


async def test_a_hanging_llm_judge_is_an_error_row_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-194e7f: the run ends, with an error for that check only."""
    from sevn.evals.evaluators import use_judge_model
    from support.evals import judge_model

    monkeypatch.setattr("sevn.evals.scoring.CHECK_TIMEOUT_S", 0.5)
    path = write_dataset(
        tmp_path / "judged.yaml",
        "cases:\n  - name: judged\n    inputs:\n      text: Reply please\n"
        "    evaluators:\n      - LLMJudge: Is it right?\n      - Contains: done\n",
    )
    use_judge_model(judge_model(gate=asyncio.Event()))
    install_agent(agent_model({}, default=[[{"kind": "text", "text": "All done."}]]))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await asyncio.wait_for(_run(path, bot["id"]), 20)
    found = {row["evaluator"]: row for row in scores(tmp_path, result.run_id)}
    assert found["LLMJudge"]["reason"] == "evaluator error: no result within 0.5s"
    assert found["Contains"]["passed"] == 1
    assert (result.failed, result.errors) == (0, 1)


def test_cli_evals_help_lists_its_commands() -> None:
    """F5: the evals commands still hang off ``sevn evals`` after the move."""
    result = _cli("evals", "--help")
    assert result.exit_code == 0, result.output
    # GitHub Actions makes Typer colour its help.
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.output)
    for command in ("run", "list", "report"):
        assert re.search(rf"^\W*{command}\b", text, re.MULTILINE), command


async def test_case_agent_is_told_its_case_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt names the case folder the file tools work in, not the bot workspace."""
    from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    seen: list[str] = []

    def answer(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        for message in messages:
            if isinstance(message, ModelRequest) and message.instructions:
                seen.append(message.instructions)
        return ModelResponse(parts=[TextPart("done")])

    path = write_dataset(tmp_path / "one.yaml", _cases(1, prefix="where"))
    install_agent(FunctionModel(answer))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"], keep=True)
    case_root = (work_dir(tmp_path) / result.run_id / "where_0").resolve()
    assert seen, "the case agent was never asked"
    assert all(f"Workspace: {case_root}" in text for text in seen), seen
    assert all(f"Workspace: {bot['workspace_path']}\n" not in text for text in seen), seen


async def test_a_run_is_closed_before_its_lock_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-4a2788: a host starting between lock release and close must not see an orphan."""
    from sevn.evals import agents, runlock

    held_at_close: list[bool] = []
    close_run = agents._close_run  # pyright: ignore[reportPrivateUsage]

    async def spying_close(run_id: str, status: str, *args: Any, **kwargs: Any) -> None:
        live_runs, _jobs = runlock.live()
        held_at_close.append(run_id in live_runs)
        await close_run(run_id, status, *args, **kwargs)

    monkeypatch.setattr(agents, "_close_run", spying_close)
    path = write_dataset(tmp_path / "one.yaml", _cases(1, prefix="lock"))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"])
    assert held_at_close == [True]
    assert _run_status(tmp_path, result.run_id)[0] == "done"


async def test_case_names_that_clean_to_one_folder_each_get_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-050ff0: ``read file``, ``read_file`` and ``Read_File`` share no workspace."""
    text = """\
cases:
  - name: read file
    inputs:
      text: Task one
  - name: read_file
    inputs:
      text: Task two
  - name: Read_File
    inputs:
      text: Task three
"""
    path = write_dataset(tmp_path / "clash.yaml", text)
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"], keep=True)
    assert _run_status(tmp_path, result.run_id)[0] == "done"
    folders = sorted(item.name for item in (work_dir(tmp_path) / result.run_id).iterdir())
    assert len(folders) == 3, folders
    assert len({name.casefold() for name in folders}) == 3, folders


async def test_every_runtime_sees_a_pinned_agent_in_its_case_folder(tmp_path: Path) -> None:
    """MC-60cc7a: ``placed`` is what each runtime opens with; unpinned agents are unchanged."""
    from sevn.domain.bots import BotRecord
    from sevn.domain.workspace import pin_workspace, placed, unpin_workspace

    bot = BotRecord.model_construct(id="bot_x", workspace_path=str(tmp_path / "bot"))
    assert placed(bot, "agt_free") is bot
    pin_workspace("agt_case", tmp_path / "case")
    try:
        assert placed(bot, "agt_case").workspace_path == str((tmp_path / "case").resolve())
        assert bot.workspace_path == str(tmp_path / "bot"), "the bot record is not changed"
    finally:
        unpin_workspace("agt_case")


async def test_recovery_keeps_a_run_that_finishes_before_the_lock_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-d162f2: a runner finishing between the snapshot and the lock check keeps its result."""
    import sqlite3

    from sevn.domain.jobs import EVAL_ORIGIN
    from sevn.evals import runlock
    from sevn.runtime.recovery import recover

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        run_id = _running_run(tmp_path, bot["id"])
        _agent, _thread, job_id = await _stage_job(bot["id"], origin=EVAL_ORIGIN)

        def finished_meanwhile() -> tuple[set[str], set[str]]:
            # The runner commits its results and releases its lock just before the check.
            with sqlite3.connect(tmp_path / "sevn.db") as db:
                db.execute(
                    "UPDATE eval_runs SET status = 'done', finished_at = '2026-12-18 09:00:00' "
                    "WHERE id = ?",
                    (run_id,),
                )
                db.execute("UPDATE jobs SET status = 'done' WHERE id = ?", (job_id,))
            return set(), set()

        monkeypatch.setattr(runlock, "live", finished_meanwhile)
        await recover()
    assert _run_status(tmp_path, run_id)[0] == "done"
    assert _job_status(tmp_path, job_id) == "done"


async def test_case_agent_skills_come_from_its_case_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-150a3c: workspace skills of a case are read from its case folder, not the bot's."""
    from sevn.runtime.runtimes import pydantic_ai

    seen: list[str] = []
    original = pydantic_ai.skill_capabilities

    async def recording(bot: Any) -> list[Any]:
        seen.append(bot.workspace_path)
        return await original(bot)

    monkeypatch.setattr(pydantic_ai, "skill_capabilities", recording)
    path = write_dataset(tmp_path / "one.yaml", _cases(1, prefix="skills"))
    install_agent(agent_model({}))
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        result = await _run(path, bot["id"], keep=True)
    case_root = (work_dir(tmp_path) / result.run_id / "skills_0").resolve()
    assert seen, "the case agent loaded no skills"
    assert set(seen) == {str(case_root)}, seen
