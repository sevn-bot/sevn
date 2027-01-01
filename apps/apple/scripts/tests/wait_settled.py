#!/usr/bin/env python3
"""Wait until a runner that just booted an iOS Simulator has settled.

The first boot starts hundreds of system services that take all the CPU and disk time for
minutes, long after the simulator reports "booted". The local host then needs up to 40 s
for one WebSocket upgrade or one saved event, so any link test can time out.

Settled means three rounds in a row with CPU to spare and a host that saves and answers a
``system.ping`` promptly. Run it with ``SEVN_HOME`` set to the host's home. It gives up
waiting after the limit and lets the tests run: they may still pass.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import time
import uuid

from sevn.probe import ProbeError, call_method

ROUNDS = 3
MIN_IDLE_PERCENT = 30.0
MAX_PING_S = 1.0


def parse_idle(text: str) -> float:
    """CPU idle share from ``top``; only its last sample covers the present."""
    found = re.findall(r"^CPU usage:.*?([\d.]+)% idle", text, re.MULTILINE)
    return float(found[-1]) if found else 0.0


def idle_percent() -> float:
    command = ["/usr/bin/top", "-l", "2", "-s", "5", "-n", "0"]
    done = subprocess.run(  # noqa: S603 — fixed macOS top argv, no shell
        command, capture_output=True, text=True, check=False
    )
    return parse_idle(done.stdout)


def ping_seconds() -> float | None:
    """Time one durable request, or ``None`` when the host did not answer in time."""
    began = time.monotonic()
    params = {"note": "settling", "op_id": f"op_settle_{uuid.uuid4().hex}"}
    try:
        asyncio.run(call_method("system.ping", dict(params)))
    except ProbeError:
        return None
    return time.monotonic() - began


def wait(limit_s: float) -> bool:
    began = time.monotonic()
    calm = 0
    while calm < ROUNDS:
        idle = idle_percent()
        ping = ping_seconds()
        waited = time.monotonic() - began
        answer = "no answer" if ping is None else f"{ping:.2f}s"
        print(
            f"settling: {idle:.0f}% CPU idle, host ping {answer}, after {waited:.0f}s", flush=True
        )
        ok = idle >= MIN_IDLE_PERCENT and ping is not None and ping <= MAX_PING_S
        calm = calm + 1 if ok else 0
        if calm < ROUNDS and waited >= limit_s:
            return False
    return True


if __name__ == "__main__":
    if not wait(float(sys.argv[1])):
        print("warning: the machine is still busy; link tests may time out", file=sys.stderr)
