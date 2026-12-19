"""Arrange helpers for the agent-evals RED suite (plan 0095).

Only third-party and test-support imports run at module level; product modules are
imported inside the helpers, so collecting a test module never needs them.

- ``evals_toml`` builds the ``config.toml`` tables an evals test needs.
- ``evals_host`` opens an in-process host (``support.memory.memory_host``) with those
  tables and one authenticated session.
- ``agent_model`` / ``judge_model`` are scripted Pydantic AI ``FunctionModel`` fakes for
  the bot's agent and the LLM judge. Neither touches the network.
- ``insert_run`` / ``insert_score`` write ``eval_runs`` / ``eval_scores`` rows with the
  plan's D5 columns through ``sqlite3``.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from support.canary import note_model_request
from support.chat import db_path, mint_id, ok, request
from support.memory import handshake, memory_host

type Step = Mapping[str, object]

DEFAULT_ONLINE_RUBRIC = "Did the reply address the request? Is it correct and complete?"


# --- config ------------------------------------------------------------------------


def evals_toml(*, on: bool = True, evals: str = "", extra: str = "") -> str:
    """``[decisions] evals_on`` plus an optional ``[evals]`` table body and other tables.

    The result is the ``config_extra`` of ``memory_host``: it goes after ``[secrets]``.
    """
    text = f"\n[decisions]\nevals_on = {'true' if on else 'false'}\n"
    if evals:
        text += "\n[evals]\n" + evals.strip() + "\n"
    if extra:
        text += "\n" + extra.strip() + "\n"
    return text


def write_config(home: Path, config_extra: str = "") -> None:
    """Write ``config.toml`` for a test that does not open ``memory_host``."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n' + config_extra, encoding="utf-8"
    )


@asynccontextmanager
async def evals_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_extra: str = "",
    *,
    worker: bool = True,
) -> AsyncIterator[tuple[Any, Any]]:
    """An in-process host with ``config_extra`` and one owner session.

    The job worker is bound to the host's hub unless ``worker`` is false (jobs then
    stay queued, as in the router's reroute tests).
    """
    import importlib

    from support.chat import arm_home

    # Protocol methods register when their api module is imported; the served app
    # imports all of them, so a test module run alone sees the same method table.
    importlib.import_module("sevn.http")
    arm_home(monkeypatch, tmp_path)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    async with memory_host(tmp_path, monkeypatch, config_extra=config_extra) as host:
        if worker:
            from sevn.runtime.worker import bind

            bind(host.hub)
        client, _session = host.open()
        await handshake(client, host.token)
        yield host, client


async def create_bot(client: Any, **extra: object) -> dict[str, Any]:
    frame, _earlier = await request(
        client, "bots.create", {"name": "Nimbus", "op_id": mint_id("op_"), **extra}
    )
    return ok(frame)


async def send(client: Any, bot_id: str, text: str) -> dict[str, Any]:
    frame, _earlier = await request(
        client, "messages.send", {"bot_id": bot_id, "text": text, "op_id": mint_id("op_")}
    )
    return ok(frame)


async def finished_turn(home: Path, client: Any, bot_id: str, text: str) -> dict[str, Any]:
    """Send ``text`` and wait until its turn has really ended. Returns the turn row.

    A final status in the database is not the end of the turn: the turn's coroutine still
    has to resume from that commit and offer the turn to online scoring. So this then waits
    for the agent's pump task. After it, ``drain_online`` sees every scoring task.
    (``Worker.settle`` gives up after a fixed number of loop turns, so it is not enough on a
    loaded machine.)
    """
    from sevn.runtime.worker import current

    from support.chat import poll_rows

    sent = await send(client, bot_id, text)
    rows = await poll_rows(
        home,
        "SELECT id, status, agent_id FROM turns WHERE job_ids LIKE ? ORDER BY started_at",
        (f"%{sent['job_id']}%",),
        lambda found: bool(found) and found[-1]["status"] in {"done", "failed", "cancelled"},
        timeout_s=30,
    )
    turn = {**dict(rows[-1]), "job_id": sent["job_id"]}
    worker = current()
    assert worker is not None
    pump = worker._tasks[turn["agent_id"]]
    _done, pending = await asyncio.wait({pump}, timeout=30)
    assert not pending, "the turn's pump did not end"
    return turn


async def create_bot_offline(home: Path, **extra: Any) -> str:
    """Create a bot without a session (for CLI tests). The database is upgraded first."""
    from sevn.domain.bots import BotService
    from sevn.store.db import upgrade

    await upgrade(f"sqlite+aiosqlite:///{db_path(home)}")
    bot = await BotService().create("Nimbus", **extra)
    return bot.id


# --- fake models ---------------------------------------------------------------------


def agent_model(
    responses: Mapping[str, Sequence[Sequence[Step]]],
    *,
    default: Sequence[Sequence[Step]] | None = None,
    gate: Any = None,
    pause: asyncio.Event | None = None,
    on_call: Callable[[str], None] | None = None,
    model_name: str = "function",
) -> Any:
    """A ``FunctionModel`` that answers per conversation.

    The first key of ``responses`` found in the conversation's first user prompt picks
    the script; ``default`` answers anything else. The n-th model request of one
    conversation gets page ``n`` of its script (the last page repeats). Steps use the
    ``fakes.models.function_model`` shape (``{"kind": "text"|"tool", ...}``).
    ``on_call(prompt)`` runs before each answer; ``gate`` is a ``fakes.models.TurnGate``
    entered on each call; ``pause`` is awaited after the answer is built.
    """
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    fallback: list[list[Step]] = [list(page) for page in (default or [[{"text": "ok"}]])]

    def _prompt(messages: list[Any]) -> str:
        for message in messages:
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                if getattr(part, "part_kind", "") == "user-prompt":
                    content = part.content
                    return content if isinstance(content, str) else json.dumps(content, default=str)
        return ""

    def _page(messages: list[Any]) -> tuple[str, list[Step]]:
        prompt = _prompt(messages)
        pages = fallback
        for key, script in responses.items():
            if key in prompt:
                pages = [list(page) for page in script]
                break
        answered = sum(1 for message in messages if isinstance(message, ModelResponse))
        return prompt, pages[min(answered, len(pages) - 1)]

    def _record(messages: list[Any], info: Any) -> None:
        note_model_request(
            {
                "model_name": model_name,
                "instructions": getattr(info, "instructions", None),
                "messages": [str(message) for message in messages],
            }
        )

    async def respond(messages: list[Any], info: Any) -> ModelResponse:
        if gate is not None:
            await gate.enter()
        _record(messages, info)
        prompt, steps = _page(messages)
        if on_call is not None:
            on_call(prompt)
        parts: list[Any] = []
        for index, step in enumerate(steps):
            if str(step.get("kind") or "text") == "tool":
                parts.append(
                    ToolCallPart(
                        tool_name=str(step.get("name") or ""),
                        args=dict(step.get("args") or {}),  # type: ignore[call-overload]
                        tool_call_id=str(step.get("tool_call_id") or f"call_{index}"),
                    )
                )
            else:
                parts.append(TextPart(content=str(step.get("text") or "")))
        if pause is not None:
            await pause.wait()
        return ModelResponse(parts=parts)

    async def stream(messages: list[Any], info: Any) -> AsyncIterator[Any]:
        if gate is not None:
            await gate.enter()
        _record(messages, info)
        prompt, steps = _page(messages)
        if on_call is not None:
            on_call(prompt)
        for index, step in enumerate(steps):
            if str(step.get("kind") or "text") == "tool":
                yield {
                    index: DeltaToolCall(
                        name=str(step.get("name") or ""),
                        json_args=json.dumps(dict(step.get("args") or {})),  # type: ignore[call-overload]
                        tool_call_id=str(step.get("tool_call_id") or f"call_{index}"),
                    )
                }
            else:
                yield str(step.get("text") or "")
        if pause is not None:
            await pause.wait()

    return FunctionModel(respond, stream_function=stream, model_name=model_name)


class JudgeCalls:
    """What a fake judge was asked: one flattened text per request."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def joined(self) -> str:
        return "\n".join(self.prompts)


def judge_model(
    *,
    passed: bool = True,
    score: float = 1.0,
    reason: str | Callable[[str], str] = "addressed the request",
    calls: JudgeCalls | None = None,
    gate: asyncio.Event | None = None,
    error: BaseException | None = None,
) -> Any:
    """A ``FunctionModel`` that grades like an LLM judge (``GradingOutput`` shape).

    ``reason`` may be a function of the judge prompt, so a test can make the judge
    echo what it saw. ``gate`` blocks each call until set; ``error`` is raised instead
    of answering.
    """
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    async def respond(messages: list[Any], info: Any) -> ModelResponse:
        prompt = "\n".join(str(message) for message in messages)
        if calls is not None:
            calls.prompts.append(prompt)
        if gate is not None:
            await gate.wait()
        if error is not None:
            raise error
        text = reason(prompt) if callable(reason) else reason
        args: dict[str, object] = {"reason": text, "pass": passed, "score": score}
        tools = list(getattr(info, "output_tools", None) or [])
        if tools:
            return ModelResponse(parts=[ToolCallPart(tool_name=tools[0].name, args=args)])
        return ModelResponse(parts=[TextPart(content=json.dumps(args))])

    return FunctionModel(respond, model_name="fake-judge")


def clear_fakes() -> None:
    """Remove every model / client / transport override an evals test may install."""
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model

    use_model(None)
    use_client(None)
    with suppress(ImportError, AttributeError):
        from sevn.evals.evaluators import use_judge_model

        use_judge_model(None)
    with suppress(ImportError, AttributeError):
        from sevn.evals.export import use_transport

        use_transport(None)


def install_agent(model: Any) -> None:
    """Script the bot's agent and a router that never asks jev for real."""
    from fakes.fake_jev import FakeJev
    from sevn.decisions.jev import use_client
    from sevn.runtime.models import use_model

    use_client(FakeJev(answers={}))
    use_model(model)


# --- evaluator context ---------------------------------------------------------------


def agent_ctx(
    text: str = "",
    *,
    tool_calls: Sequence[str] = (),
    workspace: Path | None = None,
    duration_s: float = 1.0,
    cost_usd: float | None = None,
    inputs: object = None,
    expected: object = None,
) -> Any:
    """A ``pydantic_evals`` ``EvaluatorContext`` whose output is a ``sevn`` ``AgentOutcome``."""
    from pydantic_evals.evaluators import EvaluatorContext
    from pydantic_evals.otel import SpanTreeRecordingError
    from sevn.evals.evaluators import AgentOutcome

    outcome = AgentOutcome(
        text=text,
        tool_calls=list(tool_calls),
        workspace=workspace,
        duration_s=duration_s,
        cost_usd=cost_usd,
    )
    return EvaluatorContext(
        name="case",
        inputs=inputs if inputs is not None else {"text": "do the task"},
        metadata=None,
        expected_output=expected,
        output=outcome,
        duration=duration_s,
        _span_tree=SpanTreeRecordingError("spans are not recorded in unit tests"),
        attributes={},
        metrics={},
    )


def verdicts(result: object) -> list[Any]:
    """Every ``EvaluationReason`` / scalar in an evaluator's output, as a flat list."""
    if isinstance(result, Mapping):
        return list(result.values())
    return [result]


def verdict_value(result: object) -> object:
    """The single value of an evaluator output (``EvaluationReason.value`` or a scalar)."""
    found = verdicts(result)
    assert len(found) == 1, result
    return getattr(found[0], "value", found[0])


def verdict_reason(result: object) -> str:
    found = verdicts(result)
    assert len(found) == 1, result
    reason = getattr(found[0], "reason", None)
    return reason if isinstance(reason, str) else ""


# --- store rows ----------------------------------------------------------------------


def stamp(when: datetime) -> str:
    """SQLAlchemy's SQLite ``DateTime`` text form (UTC, no offset)."""
    return when.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def insert_run(
    home: Path,
    *,
    kind: str = "offline",
    suite: str = "smoke",
    bot_id: str | None = None,
    runtime: str = "pydantic_ai",
    model: str = "anthropic:claude-haiku-4-5",
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    status: str = "done",
    summary: Mapping[str, object] | None = None,
    run_id: str | None = None,
) -> str:
    chosen = run_id or mint_id("evr_")
    started = started_at or datetime.now(UTC)
    with sqlite3.connect(db_path(home)) as db:
        db.execute(
            "INSERT INTO eval_runs (id, kind, suite, bot_id, runtime, model, started_at, "
            "finished_at, status, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                chosen,
                kind,
                suite,
                bot_id,
                runtime,
                model,
                stamp(started),
                stamp(finished_at or started),
                status,
                json.dumps(dict(summary or {"cases": 1, "passed": 1, "failed": 0, "score": 1.0})),
            ),
        )
    return chosen


def insert_score(
    home: Path,
    run_id: str,
    *,
    case: str = "case_1",
    evaluator: str = "Contains",
    score: float | None = None,
    passed: bool | None = True,
    reason: str = "",
    turn_id: str | None = None,
    cost_usd: float | None = None,
    trace_id: str | None = None,
) -> str:
    chosen = mint_id("evs_")
    with sqlite3.connect(db_path(home)) as db:
        db.execute(
            'INSERT INTO eval_scores (id, run_id, "case", turn_id, evaluator, score, passed, '
            "reason, cost_usd, trace_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                chosen,
                run_id,
                case,
                turn_id,
                evaluator,
                score,
                None if passed is None else int(passed),
                reason,
                cost_usd,
                trace_id,
            ),
        )
    return chosen


def runs(home: Path, *, kind: str | None = None) -> list[dict[str, Any]]:
    """Stored eval runs, oldest first; only those of ``kind`` when it is given."""
    from support.chat import fetch_all

    rows = fetch_all(home, "SELECT * FROM eval_runs ORDER BY started_at")
    found = [dict(row) for row in rows if kind is None or row["kind"] == kind]
    for row in found:
        if isinstance(row.get("summary"), str):
            row["summary"] = json.loads(row["summary"])
    return found


def scores(home: Path, run_id: str | None = None) -> list[dict[str, Any]]:
    from support.chat import fetch_all

    if run_id is None:
        rows = fetch_all(home, "SELECT * FROM eval_scores")
    else:
        rows = fetch_all(home, "SELECT * FROM eval_scores WHERE run_id = ?", (run_id,))
    return [dict(row) for row in rows]


def reports_dir(home: Path) -> Path:
    return home / "evals" / "reports"


def work_dir(home: Path) -> Path:
    return home / "evals" / "work"


def bot_datasets(home: Path, bot_id: str) -> Path:
    return home / "evals" / "datasets" / "bots" / bot_id


def corrections_file(home: Path) -> Path:
    return home / "evals" / "datasets" / "routing" / "corrections.jsonl"


def write_dataset(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def fake_key(prefix: str = "sk-ant-") -> str:
    """A generated string in a provider key's shape. It is not a credential."""
    return prefix + secrets.token_urlsafe(24).replace("-", "a").replace("_", "b")


async def drain_online() -> None:
    from sevn.evals.online import drain

    await drain()


__all__ = [
    "DEFAULT_ONLINE_RUBRIC",
    "JudgeCalls",
    "agent_ctx",
    "agent_model",
    "bot_datasets",
    "clear_fakes",
    "corrections_file",
    "create_bot",
    "create_bot_offline",
    "drain_online",
    "evals_host",
    "evals_toml",
    "fake_key",
    "finished_turn",
    "insert_run",
    "insert_score",
    "install_agent",
    "judge_model",
    "reports_dir",
    "runs",
    "scores",
    "send",
    "stamp",
    "verdict_reason",
    "verdict_value",
    "verdicts",
    "work_dir",
    "write_config",
    "write_dataset",
]
