"""Score with judge-jev when that binary is installed.

``run_judge_jev`` is the one call into the binary: the routing replay
(``score_routes``) and the ``JevJudge`` agent evaluator both use it. A missing
binary is skipped. The wrapper does not invent a passing verdict.

``judge-jev`` gets the sandbox's allow-listed environment plus the jev router's key, and
the key goes nowhere else.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sevn.decisions.base import object_dict, redact_text
from sevn.log import logger
from sevn.sandbox.env import child_env

_PROMPT = (
    "Judge this routing replay. Say whether each predicted intent and target "
    "match the labeled route."
)
_KEY_ENV = "TYPESAFE_API_KEY"
JUDGE_TIMEOUT_S = 120.0
_VERDICTS = frozenset({"pass", "fail", "review", "escalate", "skip"})
_CODE_VERDICT = {0: "pass", 1: "fail", 2: "review", 3: "escalate", 4: "skip"}


@dataclass(frozen=True, slots=True)
class RouteScore:
    """One labeled case and the route the decider chain returned."""

    text: str
    intent: str
    predicted_intent: str
    target: str
    predicted_target: str


@dataclass(frozen=True, slots=True)
class JevResult:
    """One judge-jev call: ``scored`` carries the verdict, the others a reason."""

    status: Literal["scored", "skipped", "error"]
    verdict: str | None = None
    reason: str = ""


async def run_judge_jev(prompt: str, reply: str, context: Mapping[str, str]) -> JevResult:
    """Run judge-jev on one payload. The caller scrubs ``reply`` and ``context`` first."""
    binary = _binary()
    if binary is None:
        return JevResult("skipped", reason="judge-jev is not installed")
    payload: dict[str, object] = {"prompt": prompt, "reply": reply, "context": dict(context)}
    with tempfile.TemporaryDirectory(prefix="sevn-eval-") as folder:
        path = Path(folder) / "judge.json"
        await asyncio.to_thread(path.write_text, json.dumps(payload), encoding="utf-8")
        try:
            answer = await _invoke(binary, path)
        except OSError:
            logger.warning("judge-jev failed")
            return JevResult("error", reason="could not be started")
    if answer is None:
        logger.warning("judge-jev timed out")
        return JevResult("error", reason=f"no verdict within {JUDGE_TIMEOUT_S:g}s")
    code, stdout = answer
    verdict = _verdict(code, stdout)
    if verdict is None:
        logger.warning("judge-jev failed")
        return JevResult("error", reason=f"no verdict (exit {code})")
    return JevResult("scored", verdict=verdict)


async def score_routes(rows: list[RouteScore]) -> dict[str, str]:
    """Call judge-jev on the replay. Skip when the tool is not installed."""
    result = await run_judge_jev(_PROMPT, _reply(rows), {})
    if result.status == "skipped":
        logger.info("judge-jev is not installed; routing judge skipped")
        return {"status": "skipped", "reason": result.reason}
    if result.status == "error" or result.verdict is None:
        return {"status": "error", "reason": f"judge-jev: {result.reason}"}
    return {"status": "scored", "verdict": result.verdict}


def _binary() -> Path | None:
    found = shutil.which("judge-jev")
    if found is None:
        return None
    path = Path(found)
    if not path.is_absolute():
        return None
    return path


def _reply(rows: list[RouteScore]) -> str:
    lines = ["Routing replay. Each line is the label, the prediction, and the message."]
    for index, row in enumerate(rows, start=1):
        lines.append(
            f"{index}. label {row.intent}/{row.target} "
            f"predicted {row.predicted_intent}/{row.predicted_target} "
            f":: {redact_text(row.text)}"
        )
    return "\n".join(lines)


async def _child_env() -> dict[str, str]:
    """The sandbox allow-list (no provider key, token or ``SEVN_SECRET_*``) plus the jev key.

    The key is ``TYPESAFE_API_KEY`` from this process's environment, else the stored
    ``provider/typesafe``, as for the router. Without one, the child gets no key.
    """
    # Imported here: the router imports the turn runner, which imports the evaluators.
    from sevn.decisions.jev import typesafe_key

    env = child_env()
    try:
        key = await asyncio.to_thread(typesafe_key)
    except Exception as exc:  # noqa: BLE001 — a broken secret store must not fail the scoring
        logger.warning("judge-jev runs without a stored key ({kind})", kind=type(exc).__name__)
        return env
    if key is not None:
        env[_KEY_ENV] = key
    return env


async def _invoke(binary: Path, payload: Path) -> tuple[int, str] | None:
    """The exit code and output, or ``None`` when judge-jev ran past ``JUDGE_TIMEOUT_S``.

    On a timeout or a cancel, judge-jev and its children are stopped.
    """
    # Imported here: the shell tool imports the domain, which this light module must not need.
    from sevn.tools.shell import run_process

    argv = [str(binary), "run", "--rubric", "assistant-reply", "--input", str(payload)]
    ran = await run_process(argv, Path.cwd(), await _child_env(), limit_s=JUDGE_TIMEOUT_S)
    return None if ran.timed_out else (ran.returncode, ran.stdout)


def _verdict(code: int, stdout: str) -> str | None:
    parsed = _object(stdout)
    if parsed is not None:
        verdict = parsed.get("verdict")
        if isinstance(verdict, str) and verdict in _VERDICTS:
            return verdict
    return _CODE_VERDICT.get(code)


def _object(stdout: str) -> dict[str, object] | None:
    try:
        loaded: object = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return object_dict(loaded)
