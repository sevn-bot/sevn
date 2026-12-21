"""The stdio filter between Claude Code and ``cua-driver mcp`` (plan 0060 D11)."""

from __future__ import annotations

import asyncio
import json
import signal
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


async def _relayed(script: str, sent: bytes) -> tuple[bytes, bytes, int | None]:
    """What Claude gets from a shell ``script`` that stands in for the driver."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(mcp_filter.__file__)),
        "/bin/sh",
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(20):
        shown, errors = await process.communicate(sent)
    return shown, errors, process.returncode


async def test_the_driver_ends_with_the_connection_and_its_stderr_is_not_shown() -> None:
    line = b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n'
    assert await _relayed(f"echo {SCREEN} >&2; cat; exit 3", line) == (line, b"", 3)


async def test_a_screenshot_sized_message_passes() -> None:
    image = {"type": "image", "data": "A" * 3_000_000, "mimeType": "image/png"}
    message = {"jsonrpc": "2.0", "id": 1, "result": {"content": [image]}}
    line = json.dumps(message).encode() + b"\n"
    assert await _relayed("cat", line) == (line, b"", 0)


async def test_stopping_the_filter_stops_the_driver() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(mcp_filter.__file__)),
        "/bin/sh",
        "-c",
        """echo '{"id": 1, "result": {}}'; exec sleep 60""",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    async with asyncio.timeout(20):
        await process.stdout.readline()
        process.terminate()
        # The driver's exit status, so it ended first and was reaped.
        assert await process.wait() != -signal.SIGTERM
