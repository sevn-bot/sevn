"""Live agent evals (plan 0095 W1.5; K-GATE ``model-key``, ``jev-key``).

Excluded by default (``-m "not live"``); ``make test LIVE=1`` runs them. Each test
skips cleanly when its credential is absent. Credentials come from the operator's
environment only and are stored in a disposable age-file home:

- ``SEVN_LIVE_EVAL_MODEL``: a catalog model id, e.g. ``anthropic:claude-haiku-4-5``.
- ``SEVN_LIVE_EVAL_KEY``: that provider's API key (stored as ``provider/<provider>``).
- ``judge-jev`` on ``PATH`` (``SEVN_LIVE_JEV_KEY`` is stored as ``provider/typesafe``
  when set).
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from support.botcore import arm_configured
from support.evals import (
    agent_ctx,
    create_bot_offline,
    evals_toml,
    reports_dir,
    runs,
    scores,
    verdicts,
)
from support.observability import store_secret

pytestmark = pytest.mark.live

_MODEL_ENV = "SEVN_LIVE_EVAL_MODEL"
_KEY_ENV = "SEVN_LIVE_EVAL_KEY"
_JEV_ENV = "SEVN_LIVE_JEV_KEY"


def _store_from_env(env_name: str, secret_name: str) -> None:
    """Store the env value; a failure never carries the value into the report."""
    __tracebackhide__ = True
    try:
        store_secret(secret_name, os.environ[env_name])
    except Exception as exc:  # noqa: BLE001 — re-raised without the frames that hold the value
        raise RuntimeError(f"storing {secret_name} failed ({type(exc).__name__})") from None


def _scrubbed(text: str) -> str:
    __tracebackhide__ = True
    for env_name in (_KEY_ENV, _JEV_ENV):
        value = os.environ.get(env_name, "")
        if value:
            text = text.replace(value, f"«{env_name}»")
    return text


def _cli(*args: str) -> Any:
    from sevn.cli import app
    from typer.testing import CliRunner

    return CliRunner().invoke(app, list(args))


@pytest.mark.xfail(strict=False, reason="green after W3")
def test_live_agent_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = os.environ.get(_MODEL_ENV, "")
    if model == "" or os.environ.get(_KEY_ENV, "") == "":
        pytest.skip("no live gate: model-key")
    provider = model.split(":", 1)[0]
    arm_configured(monkeypatch, tmp_path, '[secrets]\nbackend = "age-file"\n' + evals_toml())
    _store_from_env(_KEY_ENV, f"provider/{provider}")
    bot_id = asyncio.run(create_bot_offline(tmp_path, model=model))
    result = _cli("evals", "run", "agents", "--bot", bot_id, "--model", model)
    output = _scrubbed(result.output)
    assert result.exit_code in (0, 1), output
    bundled = [row for row in runs(tmp_path) if row["kind"] == "offline"]
    assert bundled, output
    for row in bundled:
        assert row["status"] == "done", output
        assert row["model"] == model
        assert (reports_dir(tmp_path) / f"{row['id']}.json").is_file()
        stored = scores(tmp_path, row["id"])
        assert stored, output
        assert all(item["turn_id"] for item in stored if item["evaluator"] != "timeout")
        assert row["summary"]["cases"] >= 1
    assert (result.exit_code == 0) == all(row["summary"]["failed"] == 0 for row in bundled)


@pytest.mark.xfail(strict=False, reason="green after W2")
async def test_live_jev_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if shutil.which("judge-jev") is None:
        pytest.skip("no live gate: jev-key (judge-jev is not installed)")
    from sevn.evals.evaluators import JevJudge

    arm_configured(monkeypatch, tmp_path)
    if os.environ.get(_JEV_ENV, ""):
        _store_from_env(_JEV_ENV, "provider/typesafe")
    rubric = "Is the reply a correct answer to the question?"
    good = await JevJudge(rubric=rubric).evaluate_async(
        agent_ctx("Paris is the capital of France.", inputs={"text": "What is France's capital?"})
    )
    bad = await JevJudge(rubric=rubric).evaluate_async(
        agent_ctx("Berlin is the capital of France.", inputs={"text": "What is France's capital?"})
    )
    good_values = [getattr(item, "value", item) for item in verdicts(good)]
    bad_values = [getattr(item, "value", item) for item in verdicts(bad)]
    assert good_values == [True]
    assert bad_values == [False]
