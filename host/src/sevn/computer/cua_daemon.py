"""Supervise ``cua-driver serve`` and read ``cua-driver doctor`` (plan 0060 D9).

The daemon starts on first use, is pinged with ``cua-driver call``, is restarted with
backoff (three tries), and stops after ``computer.idle_stop``. It runs in its own process
group, so stopping it stops everything it started, and :mod:`sevn.computer.orphan_guard`
stops that group if the host dies first. A daemon the user already runs is used as it is
and never stopped: the driver allows one per login session.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from sevn.browser.process import stop_group
from sevn.computer import caps
from sevn.computer.errors import ComputerError
from sevn.log import logger, redact_string

type DoctorStatus = Literal["ok", "permission_denied", "unavailable"]

_TRIES: Final = 3
_READY_S: Final = 15.0
_POLL_S: Final = 0.1
_COMMAND_S: Final = 20.0
_PING_EVERY_S: Final = 30.0
_PERMISSIONS: Final = ("Accessibility", "Screen Recording")
# A driver sees the desktop session and nothing else of the host's environment, which can
# hold provider keys.
_ENV: Final = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "LANG",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS",
        "AT_SPI_BUS_ADDRESS",
        "HYPRLAND_INSTANCE_SIGNATURE",
        "NIRI_SOCKET",
        "SWAYSOCK",
    }
)


def driver_env() -> dict[str, str]:
    """The environment for every ``cua-driver`` process the host starts."""
    kept = {
        key: value
        for key, value in os.environ.items()
        if key in _ENV or key.startswith(("LC_", "XDG_", "CUA_DRIVER_"))
    }
    return {
        **kept,
        "CUA_DRIVER_RS_TELEMETRY_ENABLED": "0",
        "CUA_DRIVER_RS_UPDATE_CHECK": "0",
        # X11 and XWayland windows only (D13). The driver's own installer can opt a desktop
        # session in to its experimental Wayland backend, which lists native windows.
        "CUA_DRIVER_RS_ENABLE_WAYLAND": "0",
        # One script would run many actions behind one log row and one risk check.
        "CUA_DRIVER_DISABLE_RUN_SCRIPT": "1",
    }


async def run_driver(path: Path, *args: str, timeout_s: float = _COMMAND_S) -> tuple[int, str]:
    """Exit code and stdout of one short driver command; ``(-1, "")`` when it cannot run."""
    try:
        process = await asyncio.create_subprocess_exec(
            str(path),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=driver_env(),
        )
    except OSError:
        return -1, ""
    try:
        async with asyncio.timeout(timeout_s):
            out, _ = await process.communicate()
    except TimeoutError:
        return -1, ""
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return process.returncode or 0, out.decode("utf-8", errors="replace")


class CuaDaemon:
    """One supervised ``cua-driver serve``."""

    def __init__(
        self,
        path: Path,
        *,
        idle_stop: float,
        backoff: float = 0.5,
        on_stop: Callable[[], None] | None = None,
    ) -> None:
        self.path = path
        self._on_stop = on_stop
        self.generation = 0
        self._idle_stop = idle_stop
        self._backoff = backoff
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._external = False
        self._holds = 0
        self._used = 0.0
        self._pinged = 0.0

    @property
    def running(self) -> bool:
        """True while a driver daemon the host started is up."""
        return self._process is not None and self._process.returncode is None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None and self.running else None

    def touch(self) -> None:
        """Count as used now: the idle stop waits another full ``idle_stop``."""
        self._used = asyncio.get_running_loop().time()

    @contextmanager
    def hold(self) -> Generator[None]:
        """Keep the daemon up for as long as one action runs or waits for approval."""
        self._holds += 1
        try:
            yield
        finally:
            self._holds -= 1
            self.touch()

    async def health(self) -> bool:
        """Ping the daemon with a read-only call."""
        if not self.running and not self._external:
            return False
        code, _ = await run_driver(self.path, "call", "get_config", "{}")
        return code == 0

    async def ensure_started(self) -> None:
        """Start the daemon, or restart one that died or stopped answering."""
        async with self._lock:
            self.touch()
            if await self._usable():
                return
            await self._stop_owned()
            self._external = await self._someone_else_serves()
            if self._external:
                self.generation += 1
                logger.info("using the cua-driver daemon that is already running")
                return
            for attempt in range(_TRIES):
                if attempt:
                    await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
                with self.hold():
                    started = await self._start()
                if started:
                    self.generation += 1
                    logger.info("cua-driver daemon started")
                    return
                await self._stop_owned()
            raise ComputerError(
                "driver_unavailable",
                f"Cua Driver did not start after {_TRIES} tries; run `sevn doctor` on the host",
            )

    async def stop(self) -> None:
        """Stop the daemon the host started. A daemon the user runs is left alone."""
        async with self._lock:
            await self._stop_owned()
            self._external = False

    async def _usable(self) -> bool:
        now = asyncio.get_running_loop().time()
        if self.running and now - self._pinged < _PING_EVERY_S:
            return True
        if not await self.health():
            return False
        self._pinged = now
        return True

    async def _someone_else_serves(self) -> bool:
        code, _ = await run_driver(self.path, "status")
        return code == 0

    async def _start(self) -> bool:
        try:
            process = await asyncio.create_subprocess_exec(
                str(self.path),
                "serve",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=driver_env(),
                start_new_session=True,
            )
        except OSError:
            return False
        self._process = process
        self._supervisor = asyncio.create_task(self._supervise(process), name="cua-driver")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _READY_S
        while self.running and loop.time() < deadline:
            if await self.health():
                self._pinged = loop.time()
                return self.running
            await asyncio.sleep(_POLL_S)
        return False

    async def _supervise(self, process: asyncio.subprocess.Process) -> None:
        """Wait for the daemon to exit or go idle; then, or when cancelled, stop its group."""
        loop = asyncio.get_running_loop()
        guard: asyncio.subprocess.Process | None = None
        try:
            guard = await _orphan_guard(process.pid)
            while process.returncode is None:
                left = (
                    self._idle_stop if self._holds else self._used + self._idle_stop - loop.time()
                )
                if left <= 0:
                    logger.info("cua-driver daemon idle; stopping it")
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=left)
        finally:
            if self._process is process:
                self._process = None
            if self._on_stop is not None:
                self._on_stop()
            await stop_group(process, grace=0)
            await _dismiss(guard)

    async def _stop_owned(self) -> None:
        supervisor = self._supervisor
        self._supervisor = None
        if supervisor is None:
            return
        if self._process is not None:
            supervisor.cancel()
        # Otherwise it is already stopping the group: let that finish.
        await asyncio.wait({supervisor})


async def _orphan_guard(group: int) -> asyncio.subprocess.Process | None:
    script = Path(__file__).with_name("orphan_guard.py")
    try:
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(script),
            str(group),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            start_new_session=True,
        )
    except OSError:
        logger.warning("cua-driver has no orphan guard; a host crash can leave it running")
        return None


async def _dismiss(guard: asyncio.subprocess.Process | None) -> None:
    if guard is None or guard.stdin is None:
        return
    with contextlib.suppress(OSError):
        guard.stdin.write(b"stopped\n")
        await guard.stdin.drain()
        guard.stdin.close()
    await guard.wait()


# --- doctor --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """What ``cua-driver doctor --json`` (and the macOS permission check) says."""

    status: DoctorStatus
    message: str
    version: str | None = None
    raw: dict[str, object] | None = None


def _mapping(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _denied(names: list[str]) -> str:
    return (
        f"Cua Driver lacks the {' and '.join(names)} permission; grant it in "
        "System Settings > Privacy & Security on the host"
    )


def parse_doctor(payload: object) -> DoctorReport:
    """Reduce the driver's report to one status: permissions first, then anything failing."""
    raw = _mapping(payload)
    version = _mapping(raw.get("build")).get("version")
    known = version if isinstance(version, str) else None
    probes = raw.get("probes")
    failing = (
        [
            probe
            for probe in (_mapping(item) for item in cast("list[object]", probes))
            if probe.get("status") not in ("ok", "warn")
        ]
        if isinstance(probes, list)
        else []
    )
    if raw.get("ok") is True and not failing:
        return DoctorReport("ok", "Cua Driver is ready", known, raw)
    texts = [f"{probe.get('label', '')}: {probe.get('message', '')}" for probe in failing]
    missing = [name for name in _PERMISSIONS if any(name in text for text in texts)]
    if missing:
        return DoctorReport("permission_denied", _denied(missing), known, raw)
    detail = redact_string("; ".join(texts)) or "its doctor reports a problem"
    return DoctorReport("unavailable", f"Cua Driver is not working: {detail}", known, raw)


async def examine(path: Path) -> DoctorReport:
    """Run the driver's doctor, plus the macOS permission check it leaves out.

    Upstream's doctor has no Accessibility or Screen Recording probe; only a running daemon
    can answer for the driver's own identity. Without one, asking would open the app, so
    the permission state is left unchecked until the daemon runs.
    """
    _, text = await run_driver(path, "doctor", "--json")
    try:
        payload = json.loads(text)
    except ValueError:
        return DoctorReport("unavailable", "Cua Driver's doctor gave no answer")
    report = parse_doctor(payload)
    if report.status != "ok" or caps.host_platform() != "darwin":
        return report
    if (await run_driver(path, "status"))[0] != 0:
        return report
    _, text = await run_driver(path, "permissions", "status", "--json")
    try:
        granted = _mapping(json.loads(text))
    except ValueError:
        return report
    fields = ("accessibility", "screen_recording")
    missing = [
        name for name, key in zip(_PERMISSIONS, fields, strict=True) if granted.get(key) is False
    ]
    if not missing:
        return report
    return DoctorReport("permission_denied", _denied(missing), report.version, report.raw)
