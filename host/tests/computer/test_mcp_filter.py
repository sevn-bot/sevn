"""The stdio filter between Claude Code and ``cua-driver mcp`` (plan 0060 D11)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sevn.computer import mcp_filter

SCREEN = "typed-into-Project-Falcon"


def _cleaned(message: object) -> Any:
    shown = mcp_filter.clean(json.dumps(message).encode() + b"\n")
    assert shown is not None
    assert SCREEN not in shown.decode()
    return json.loads(shown)


def test_failed_results_and_protocol_errors_lose_their_text() -> None:
    result = {
        "content": [{"type": "text", "text": SCREEN}],
        "structuredContent": {"window": SCREEN},
        "isError": True,
    }
    failed = _cleaned({"jsonrpc": "2.0", "id": 7, "result": result})
    assert failed["id"] == 7
    assert failed["result"] == {
        "content": [{"type": "text", "text": mcp_filter.NOTICE}],
        "isError": True,
    }
    error = {"code": -32602, "message": SCREEN, "data": {"title": SCREEN}}
    refused = _cleaned({"jsonrpc": "2.0", "id": 8, "error": error})
    assert refused["error"] == {"code": -32602, "message": mcp_filter.NOTICE}


@pytest.mark.parametrize(
    "message",
    [
        {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
        {"jsonrpc": "2.0", "id": 2, "result": {"content": [], "isError": False}},
        {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
    ],
)
def test_other_messages_pass_unchanged(message: dict[str, Any]) -> None:
    line = json.dumps(message).encode() + b"\n"
    assert mcp_filter.clean(line) == line


@pytest.mark.parametrize("line", [SCREEN.encode(), b'["' + SCREEN.encode() + b'"]', b"\xff\n"])
def test_lines_that_are_not_messages_are_dropped(line: bytes) -> None:
    assert mcp_filter.clean(line) is None


def test_the_driver_ends_with_the_connection_and_its_stderr_is_not_shown() -> None:
    """``cat`` stands in for a driver that answers until its stdin closes."""
    driver = ["/bin/sh", "-c", f"echo {SCREEN} >&2; cat; exit 3"]
    line = b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n'
    done = subprocess.run(  # noqa: S603 — fixed test command
        [sys.executable, "-I", str(Path(mcp_filter.__file__)), *driver],
        input=line,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert (done.stdout, done.stderr, done.returncode) == (line, b"", 3)
