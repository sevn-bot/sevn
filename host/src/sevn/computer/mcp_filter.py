"""Run ``cua-driver mcp`` for Claude Code without its error texts (plan 0060 D11).

Claude Code gives a failed MCP call's text to the model, and none of its hooks can replace
it: ``PostToolUseFailure`` may only add context. Driver errors can quote window titles and
typed text, so this script sits between the two and swaps every error for a fixed notice.

Run as a script with the driver's command line as its arguments. The driver reads this
process's own stdin, so it ends when Claude closes the connection, also after a SIGKILL here.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from types import FrameType
from typing import Final, cast

NOTICE: Final = (
    "The computer action failed. sevn withheld the driver's message because it can quote the "
    "screen. Take a new snapshot before you try again."
)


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


def main() -> int:
    # The driver's own diagnostics can quote the screen too, and Claude keeps MCP logs.
    with (
        subprocess.Popen(  # noqa: S603 — the driver path the host resolved
            sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as driver
    ):

        def stop(_signal: int, _frame: FrameType | None) -> None:
            driver.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            for line in driver.stdout or ():
                if (shown := clean(line)) is not None:
                    sys.stdout.buffer.write(shown)
                    sys.stdout.buffer.flush()
        except BrokenPipeError:
            driver.terminate()
        return driver.wait()


if __name__ == "__main__":
    sys.exit(main())
