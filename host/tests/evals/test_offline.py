"""Offline agent eval runner and CLI (plan 0095 D3, D8; convention 12).

Contract under test: ``sevn.evals.agents.run`` and the ``sevn evals run agents``,
``sevn evals list`` and ``sevn evals report`` commands. Every case runs on the
scripted ``FunctionModel`` from ``support.evals.agent_model``; no model is called.
"""

from __future__ import annotations

import asyncio
import json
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

W3 = pytest.mark.xfail(strict=False, reason="green after W3")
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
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


@W3
@pytest.mark.parametrize("value", ["0", "5"])
def test_cli_concurrency_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--concurrency", value)
    assert result.exit_code == 2, result.output
    assert "concurrency" in result.output.lower(), "the usage error is about the bound"
    assert value in result.output
    assert runs(tmp_path) == []


@W3
def test_cli_unknown_suite_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_id = _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--suite", "no_such_suite")
    assert result.exit_code == 2, result.output
    assert "no_such_suite" in result.output
    assert runs(tmp_path) == []


@W3
def test_cli_unknown_bot_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cli_home(tmp_path, monkeypatch)
    result = _cli("evals", "run", "agents", "--bot", "bot_missing")
    assert result.exit_code != 0
    assert "bot_missing" in result.output
    assert runs(tmp_path) == []


@W3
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


@W3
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


@W3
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
