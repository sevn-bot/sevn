"""Start and stop a bot's Chrome process group (plan 0060 D2).

Chrome runs in its own session (``start_new_session``), so the launcher can stop
the browser and every helper it forked with one ``killpg``. In pipe mode Chrome
reads commands on fd 3 and writes replies on fd 4; in port mode it writes the
ephemeral port to ``DevToolsActivePort`` in the profile.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sevn.browser.chrome import Transport

LOCK_FILES: Final[tuple[str, ...]] = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "DevToolsActivePort",
)
_PIPE_LIMIT: Final[int] = 1 << 20
_TERM_GRACE: Final[float] = 2.0
_POLL: Final[float] = 0.05
# Child-side pipe ends are moved to at least this fd so ``dup2`` onto 3 and 4
# can never overwrite the other end.
_HIGH_FD: Final[int] = 10


@dataclass(slots=True)
class Spawned:
    """A started Chrome and, in pipe mode, its DevTools streams."""

    process: asyncio.subprocess.Process
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None


async def spawn(argv: list[str], *, transport: Transport, profile: Path, log_path: Path) -> Spawned:
    """Start ``argv`` in a new session with its output in ``log_path``."""
    log = await asyncio.to_thread(_open_log, log_path)
    try:
        if transport == "port":
            await asyncio.to_thread(_unlink, profile / "DevToolsActivePort")
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
            return Spawned(process)
        return await _spawn_with_pipe(argv, log)
    finally:
        os.close(log)


async def _spawn_with_pipe(argv: list[str], log: int) -> Spawned:
    to_chrome_r, to_chrome_w = os.pipe()
    from_chrome_r, from_chrome_w = os.pipe()
    child_in = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD_CLOEXEC, _HIGH_FD)
    child_out = fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD_CLOEXEC, _HIGH_FD)
    os.close(to_chrome_r)
    os.close(from_chrome_w)

    def wire() -> None:
        # Runs in the child between fork and exec: only async-signal-safe dup2.
        os.dup2(child_in, 3)
        os.dup2(child_out, 4)

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            # fds 3 and 4 are made in ``wire``; every other host fd is close-on-exec.
            close_fds=False,
            preexec_fn=wire,  # dup2 only: asyncio has no way to remap fds
        )
    except BaseException:
        for fd in (to_chrome_w, from_chrome_r):
            os.close(fd)
        raise
    finally:
        os.close(child_in)
        os.close(child_out)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_PIPE_LIMIT)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(from_chrome_r, "rb", buffering=0)
    )
    write_transport, write_protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, os.fdopen(to_chrome_w, "wb", buffering=0)
    )
    writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
    return Spawned(process, reader, writer)


def _open_log(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def read_devtools_port(profile: Path) -> tuple[int, str] | None:
    """``(port, browser path)`` from ``DevToolsActivePort``, once Chrome wrote it."""
    try:
        lines = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2 or not lines[0].strip().isdigit():
        return None
    return int(lines[0].strip()), lines[1].strip()


def log_tail(path: Path, *, limit: int = 600) -> str:
    """The end of Chrome's log, for an error message."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-limit:]


def clear_profile_locks(profile: Path) -> None:
    """Remove Chrome's singleton files once no process owns the profile."""
    for name in LOCK_FILES:
        _unlink(profile / name)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def group_alive(pgid: int) -> bool:
    """True while any process of the group exists."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def stop_group(process: asyncio.subprocess.Process, *, grace: float) -> None:
    """Give Chrome ``grace`` seconds to exit, then SIGTERM and SIGKILL its whole group.

    Helpers (renderers, the GPU process, anything Chrome forked) share the group, so
    none of them outlives the browser.
    """
    pgid = process.pid
    if grace > 0:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=grace)
    if process.returncode is None or group_alive(pgid):
        _signal_group(pgid, signal.SIGTERM)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TERM_GRACE
        # No event exists for "the group is empty": poll it.
        while (process.returncode is None or group_alive(pgid)) and loop.time() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(_POLL)
    if process.returncode is None or group_alive(pgid):
        _signal_group(pgid, signal.SIGKILL)
    await process.wait()


async def reap_stale_owner(profile: Path) -> None:
    """Stop a leftover Chrome that still holds ``profile`` (a crashed host), then unlock it.

    The owner comes from the ``SingletonLock`` link (``<host>-<pid>``). It is stopped
    only when its command line names this profile, so an unrelated process that
    reused the pid is never signalled.
    """
    pid = _lock_owner(profile)
    if pid is not None and pid != os.getpid() and _alive(pid):
        if not await _runs_profile(pid, profile):
            return
        _signal_pid(pid, signal.SIGTERM)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TERM_GRACE
        while _alive(pid) and loop.time() < deadline:  # noqa: ASYNC110 — polling a foreign pid
            await asyncio.sleep(_POLL)
        if _alive(pid):
            _signal_pid(pid, signal.SIGKILL)
    await asyncio.to_thread(clear_profile_locks, profile)


def _lock_owner(profile: Path) -> int | None:
    try:
        target = os.readlink(profile / "SingletonLock")
    except OSError:
        return None
    _host, _sep, pid = target.rpartition("-")
    return int(pid) if pid.isdigit() else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_pid(pid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, sig)


async def _runs_profile(pid: int, profile: Path) -> bool:
    cmdline = await _cmdline(pid)
    return f"--user-data-dir={profile}" in cmdline


async def _cmdline(pid: int) -> str:
    proc_file = Path(f"/proc/{pid}/cmdline")
    if sys.platform.startswith("linux"):
        try:
            raw = await asyncio.to_thread(proc_file.read_bytes)
        except OSError:
            return ""
        return raw.replace(b"\0", b" ").decode("utf-8", errors="replace")
    try:
        ps = await asyncio.create_subprocess_exec(
            "ps",
            "-p",
            str(pid),
            "-o",
            "args=",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return ""
    out, _err = await ps.communicate()
    return out.decode("utf-8", errors="replace") if ps.returncode == 0 else ""


__all__ = [
    "LOCK_FILES",
    "Spawned",
    "clear_profile_locks",
    "group_alive",
    "log_tail",
    "read_devtools_port",
    "reap_stale_owner",
    "spawn",
    "stop_group",
]
