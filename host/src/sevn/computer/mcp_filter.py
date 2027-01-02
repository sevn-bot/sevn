"""Run ``cua-driver mcp`` for Claude Code without its error texts (plan 0060 D11).

Claude Code gives a failed MCP call's text to the model, and none of its hooks can replace
it: ``PostToolUseFailure`` may only add context. Driver errors can quote window titles and
typed text, so this script sits between the two and swaps every error for a fixed notice.

Run as a script with the driver's command line as its arguments. The driver reads this
process's own stdin, so it ends when Claude closes the connection, also after a SIGKILL here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
from typing import Final, cast

NOTICE: Final = (
    "The computer action failed. sevn withheld the driver's message because it can quote the "
    "screen. Take a new snapshot before you try again."
)

#: One message is one line, and a screenshot makes it megabytes long.
_LINE_LIMIT: Final = 256 * 1024 * 1024


def _fields(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def clean(line: bytes) -> bytes | None:
    """One message for Claude, or ``None`` for a line that is not a JSON-RPC message."""
    try:
        message = _fields(json.loads(line))
    except ValueError:
        return None
    if not message:
        return None
    if "error" in message:
        code = _fields(message["error"]).get("code")
        message["error"] = {"code": code if isinstance(code, int) else -32603, "message": NOTICE}
    elif _fields(message.get("result")).get("isError"):
        message["result"] = {"content": [{"type": "text", "text": NOTICE}], "isError": True}
    else:
        return line
    return json.dumps(message).encode() + b"\n"


async def relay(command: list[str]) -> int:
    """Run the driver until it ends, passing on what :func:`clean` allows."""
    driver = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        # The driver's own diagnostics can quote the screen too, and Claude keeps MCP logs.
        stderr=asyncio.subprocess.DEVNULL,
        limit=_LINE_LIMIT,
    )

    def stop() -> None:
        with contextlib.suppress(ProcessLookupError):
            driver.terminate()

    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop)
    try:
        while driver.stdout is not None and (line := await driver.stdout.readline()):
            if (shown := clean(line)) is not None:
                sys.stdout.buffer.write(shown)
                sys.stdout.buffer.flush()
    except BrokenPipeError:
        stop()
    return await driver.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(relay(sys.argv[1:])))
