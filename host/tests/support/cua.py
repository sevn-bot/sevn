"""Fake Cua Driver arrangement for the computer-use RED suite (plan 0060 W1).

``fake_driver(tmp)`` writes an executable ``cua-driver`` shim that runs
``fakes/fake_cua_driver.py`` with a private state directory. Tests read what
the driver saw through :class:`FakeDriver`. ``driver_tarball`` builds a release
archive in the upstream layouts for the install tests (served from loopback).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from support.repo import repo_root

FAKES = repo_root() / "host" / "tests" / "fakes"
VERSION = "0.73.7"
# W0.3 record: the pins cua_pins.json must carry.
PINNED_TAG = "cua-driver-rs-v0.73.7"
PINNED_SHA256 = {
    "darwin-arm64": "fddbfc2f633e6d9309bc75ef7fd4211368f4ca732cf0dcaccd5c4d5e49b0551c",
    "darwin-x64": "fddbfc2f633e6d9309bc75ef7fd4211368f4ca732cf0dcaccd5c4d5e49b0551c",
    "linux-x64": "dd1fe766084961b7b13117b87321d7fc501ace870eb2d50330ef94921ba1081e",
    "linux-arm64": "78fb9aa5808d9957a5d2fa1f6d65bd490ca1a724806760a71d38c51afd26d680",
}
PINNED_ASSETS = {
    "darwin-arm64": "cua-driver-rs-0.73.7-darwin-universal.tar.gz",
    "darwin-x64": "cua-driver-rs-0.73.7-darwin-universal.tar.gz",
    "linux-x64": "cua-driver-rs-0.73.7-linux-x86_64-binary.tar.gz",
    "linux-arm64": "cua-driver-rs-0.73.7-linux-arm64-binary.tar.gz",
}


@dataclass
class FakeDriver:
    """One fake ``cua-driver`` and its state directory."""

    path: Path
    state: Path

    def configure(self, **values: Any) -> None:
        config = self.state / "config.json"
        current: dict[str, Any] = {}
        if config.is_file():
            current = json.loads(config.read_text(encoding="utf-8"))
        current.update(values)
        config.write_text(json.dumps(current), encoding="utf-8")

    def calls(self) -> list[list[str]]:
        """argv of every invocation, oldest first."""
        return [entry["argv"] for entry in _jsonl(self.state / "calls.jsonl")]

    def tool_calls(self, name: str | None = None) -> list[dict[str, Any]]:
        """MCP tool calls the fake server received."""
        entries = _jsonl(self.state / "tools.jsonl")
        return [entry for entry in entries if name is None or entry["tool"] == name]

    def environments(self) -> list[dict[str, Any]]:
        """``argv``, ``env`` (variable names) and ``cua_env`` of every invocation."""
        return _jsonl(self.state / "calls.jsonl")

    def user_serve(self) -> int:
        """Start a daemon as the user would, outside sevn; returns its pid."""

        async def launch() -> None:
            await asyncio.to_thread(
                subprocess.Popen, [str(self.path), "serve"], start_new_session=True
            )

        asyncio.run(launch())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (pid := self.serve_pid()) is not None:
                return pid
            time.sleep(0.02)
        raise AssertionError("the fake cua-driver did not start")

    def serve_count(self) -> int:
        return sum(1 for argv in self.calls() if argv[:1] == ["serve"])

    def serve_pid(self) -> int | None:
        path = self.state / "serve.pid"
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        return pid if alive(pid) else None

    def kill_serve(self) -> None:
        pid = self.serve_pid()
        if pid is not None:
            os.kill(pid, signal.SIGKILL)

    def cleanup(self) -> None:
        pid = self.serve_pid()
        if pid is not None:
            os.kill(pid, signal.SIGKILL)


def fake_driver(root: Path, *, name: str = "cua-driver", **config: Any) -> FakeDriver:
    """Write an executable shim at ``root/bin/<name>`` and return its handle."""
    bin_dir = root / "bin"
    state = root / "cua-state"
    bin_dir.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / name
    script = FAKES / "fake_cua_driver.py"
    shim.write_text(
        "#!/bin/sh\n"
        f"FAKE_CUA_STATE={shlex.quote(str(state))}\n"
        f"FAKE_CUA_SELF={shlex.quote(str(shim))}\n"
        "export FAKE_CUA_STATE FAKE_CUA_SELF\n"
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    driver = FakeDriver(path=shim, state=state)
    if config:
        driver.configure(**config)
    return driver


def shim_text(driver: FakeDriver) -> str:
    return driver.path.read_text(encoding="utf-8")


def driver_tarball(platform_key: str, *, binary: bytes, version: str = VERSION) -> bytes:
    """A release archive in the upstream layout for ``platform_key``.

    macOS: ``cua-driver-rs-<v>-darwin-universal/{cua-driver,CuaDriver.app/...}``.
    Linux: ``cua-driver`` and ``libcua_driver_sdk.so`` at the archive root.
    """
    members: dict[str, tuple[bytes, int]] = {}
    if platform_key.startswith("darwin"):
        top = f"cua-driver-rs-{version}-darwin-universal"
        members[f"{top}/cua-driver"] = (binary, 0o755)
        members[f"{top}/CuaDriver.app/Contents/MacOS/cua-driver"] = (binary, 0o755)
        members[f"{top}/CuaDriver.app/Contents/Info.plist"] = (b"<plist/>", 0o644)
        members[f"{top}/LICENSE"] = (b"MIT", 0o644)
    else:
        members["cua-driver"] = (binary, 0o755)
        members["libcua_driver_sdk.so"] = (b"\x7fELF-fake", 0o644)
    return _tar(members)


def tarball_with(*extra: tuple[str, str, str]) -> bytes:
    """A Linux release archive plus ``(kind, name, target)`` members.

    ``kind`` is ``file`` (``target`` is its text), ``symlink`` or ``hardlink``.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for kind, name, target in (("file", "cua-driver", "#!/bin/sh\nexit 0\n"), *extra):
            info = tarfile.TarInfo(name)
            info.mode = 0o755
            if kind == "file":
                data = target.encode()
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                continue
            info.type = {"symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}[kind]
            info.linkname = target
            archive.addfile(info)
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fake_binary(marker: str) -> bytes:
    """A tiny executable that prints a marker, so the installed copy can be run."""
    return f"#!/bin/sh\necho 'cua-driver {VERSION} {marker}'\n".encode()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        waited, _status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    return waited == 0


def _tar(members: dict[str, tuple[bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, (data, mode) in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
