"""Stop a process group when the host dies without cleaning up (plan 0060 D9).

Run as a script next to ``cua-driver serve`` with the group id as its argument. Its stdin is
a pipe only the host holds. A line on it means the host stopped the driver itself; end of
file without one means the host is gone (a crash or SIGKILL), so the group is stopped here.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time


def main() -> None:
    group = int(sys.argv[1])
    if sys.stdin.buffer.readline():
        return
    for wanted, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 0.0)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, wanted)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                time.sleep(0.05)
                os.killpg(group, 0)


if __name__ == "__main__":
    main()
