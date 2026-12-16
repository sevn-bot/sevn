"""Fake ``cua-driver`` CLI for install, daemon, doctor and toolset tests (plan 0060 W1).

Run through the shim ``support.cua.fake_driver`` writes: the shim exports
``FAKE_CUA_STATE`` (a per-test directory) and ``FAKE_CUA_SELF`` (the shim path),
then execs this file. Behaviour comes from ``$FAKE_CUA_STATE/config.json``:

- ``version``: what ``--version`` and ``doctor`` report (default ``0.73.7``);
- ``doctor``: ``ok`` | ``broken``. As in the real driver, doctor never mentions the macOS
  permissions;
- ``granted``: the macOS grants. ``permissions status --json`` reports them while ``serve``
  runs, and ``unknown`` otherwise (the real one would open the app to ask);
- ``serve``: ``ok`` (stay up until SIGTERM) | ``exit`` (exit 1 at once).

Every invocation is appended to ``calls.jsonl`` with the names of its environment variables
and the values of the ``CUA_*`` ones. ``serve`` keeps its pid in ``serve.pid`` while it
runs. ``mcp`` runs :mod:`fake_cua_mcp`.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any


def _state() -> Path:
    return Path(os.environ["FAKE_CUA_STATE"])


def _config() -> dict[str, Any]:
    path = _state() / "config.json"
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _log(argv: list[str]) -> None:
    with (_state() / "calls.jsonl").open("a", encoding="utf-8") as handle:
        entry = {
            "argv": argv,
            "env": sorted(os.environ),
            "cua_env": {key: value for key, value in os.environ.items() if key.startswith("CUA_")},
        }
        handle.write(json.dumps(entry) + "\n")


def _serve_pid() -> int | None:
    path = _state() / "serve.pid"
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def _version() -> str:
    return str(_config().get("version", "0.73.7"))


def _doctor_payload() -> dict[str, Any]:
    broken = _config().get("doctor", "ok") == "broken"
    probes: list[dict[str, Any]] = [
        {
            "label": "binary",
            "status": "ok",
            "message": f"cua-driver {_version()} (fake)",
            "detail": "git: fake",
        },
        {"label": "install dir", "status": "ok", "message": os.environ.get("FAKE_CUA_SELF", "")},
        # A first run warns here; a warning is not a failure.
        {"label": "home dir", "status": "warn", "message": "does not exist yet"},
        {"label": "telemetry", "status": "ok", "message": "disabled via environment"},
    ]
    if broken:
        probes.append({"label": "X11 display", "status": "err", "message": "cannot connect"})
    return {
        "build": {"version": _version(), "git_sha": "fake", "exe_sha256": "0" * 64},
        "ok": not broken,
        "probes": probes,
    }


def _permissions_payload() -> dict[str, Any]:
    if _serve_pid() is None:
        return {"daemon_running": False, "status": "unknown", "reason": "not running"}
    return {**_fake_mcp().permissions(), "daemon_running": True}


def _fake_mcp() -> Any:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fake_cua_mcp

    return fake_cua_mcp


def _serve() -> int:
    if _config().get("serve", "ok") == "exit":
        sys.stderr.write("fake cua-driver serve: crashed on start\n")
        return 1
    pid_file = _state() / "serve.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    stopping = False

    def _stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while not stopping:
            time.sleep(0.05)
    finally:
        pid_file.unlink(missing_ok=True)
    return 0


def main(argv: list[str]) -> int:
    _log(argv)
    command = argv[0] if argv else ""
    if command in ("--version", "version"):
        print(f"cua-driver {_version()}")
        return 0
    if command == "serve":
        return _serve()
    if command == "call":
        if _serve_pid() is None:
            sys.stderr.write("Cua Driver daemon is not running\n")
            return 1
        print(json.dumps({"ok": True, "tool": argv[1] if len(argv) > 1 else ""}))
        return 0
    if command == "status":
        if _serve_pid() is None:
            print("Cua Driver daemon is not running")
            return 1
        print("Cua Driver daemon is running")
        return 0
    if command == "stop":
        pid = _serve_pid()
        if pid is not None:
            os.kill(pid, signal.SIGTERM)
        return 0
    if command == "doctor":
        payload = _doctor_payload()
        if "--json" in argv:
            print(json.dumps(payload))
        else:
            for probe in payload["probes"]:
                print(f"[{probe['status']}] {probe['label']}: {probe['message']}")
        return 0 if payload["ok"] else 1
    if command == "mcp-config":
        entry = {"command": os.environ.get("FAKE_CUA_SELF", "cua-driver"), "args": ["mcp"]}
        print(json.dumps({"mcpServers": {"cua-driver": entry}}, indent=2))
        return 0
    if command == "permissions" and argv[1:] == ["status", "--json"]:
        print(json.dumps(_permissions_payload()))
        return 0
    if command == "mcp":
        _fake_mcp().main()
        return 0
    sys.stderr.write(f"fake cua-driver: unknown command {command!r}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
