"""The one path from a bot to Cua Driver (plan 0060 D9-D11).

Pydantic AI turns, and the Codex and ACP runtimes through the sevn MCP bridge, call
:func:`run_action`. It checks both switches again, logs the action, calls the driver, learns
what the result showed, drops native windows on Wayland, and redacts. Claude Code talks to
the driver itself; :mod:`sevn.computer.claude_gate` applies the same steps around its calls.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from sevn.computer import caps, control
from sevn.computer.action_log import begin, finish
from sevn.computer.cua_daemon import CuaDaemon, driver_env, examine, run_driver
from sevn.computer.cua_install import Driver, missing_message, resolve_driver
from sevn.computer.errors import ComputerError
from sevn.computer.mcp_filter import NOTICE as FAILED_NOTICE
from sevn.computer.policy import (
    TOOLS,
    Args,
    ScreenMemory,
    adds_elements,
    body,
    forget_all,
    hidden_arg,
    memory_for,
    shape_args,
)
from sevn.config import Settings
from sevn.domain.bots import BotRecord, BotService
from sevn.log import logger
from sevn.secrets.redact_tools import redact_tool_result

_CONNECT_S: Final = 20.0
_CALL_S: Final = 120.0


def computer_enabled(bot: BotRecord, settings: Settings) -> bool:
    """Both switches: the bot's ``computer_use`` and the host's ``computer_use.enabled``."""
    return bot.computer_use and settings.computer_use.enabled


async def require_enabled(bot_id: str) -> tuple[BotRecord, Settings]:
    """Read both switches now. A CLI session can outlive a change of either."""
    from sevn.control.native import restricted_host

    bot = await BotService().get(bot_id)
    settings = await asyncio.to_thread(Settings.load)
    if not computer_enabled(bot, settings) or await restricted_host():
        raise ComputerError("disabled", "computer use is off for this bot or this host")
    return bot, settings


def x11_windows(payload: Args) -> Args:
    """``payload`` without the windows that have no X11 id (Wayland hosts, D13).

    The pinned driver has no ``x11_window_id``: run with :func:`driver_env` it lists X11
    windows only, and ``window_id`` is the X11 id. Such a list is returned as it is.
    """
    windows = payload.get("windows")
    if not isinstance(windows, list):
        return payload
    rows = [body(row) for row in cast("list[object]", windows)]
    if not any("x11_window_id" in row for row in rows):
        return payload
    return {**payload, "windows": [row for row in rows if row.get("x11_window_id")]}


# --- driver, daemon and sessions -----------------------------------------------


class _Session:
    """One ``cua-driver mcp`` connection, opened and closed inside its own task."""

    def __init__(self, entry: dict[str, object], generation: int) -> None:
        self.generation = generation
        self._entry = entry
        self._closing = asyncio.Event()
        self._ready: asyncio.Future[ClientSession] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._serve(), name="cua-driver-mcp")

    @property
    def alive(self) -> bool:
        return not self._task.done() and not self._closing.is_set()

    async def client(self) -> ClientSession:
        return await asyncio.shield(self._ready)

    def retire(self) -> None:
        """Let the connection close on its own; the next call opens another."""
        self._closing.set()

    async def close(self) -> None:
        self._closing.set()
        if not self._ready.done():
            self._task.cancel()
        await asyncio.wait({self._task})

    async def _serve(self) -> None:
        params = StdioServerParameters(
            command=str(self._entry["command"]),
            args=[str(item) for item in cast("list[object]", self._entry["args"])],
            env=driver_env(),
        )
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(_CONNECT_S):
                    # The driver's own diagnostics can quote window titles and typed text.
                    sink = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))  # noqa: ASYNC230 — no disk I/O
                    read, write = await stack.enter_async_context(stdio_client(params, sink))
                    client = await stack.enter_async_context(ClientSession(read, write))
                    await client.initialize()
                self._ready.set_result(client)
                await self._closing.wait()
        except Exception as exc:  # noqa: BLE001 — every transport failure becomes one typed error
            if not self._ready.done():
                self._ready.set_exception(_unavailable())
                # A caller may have gone away before reading it.
                self._ready.exception()
            logger.warning("cua-driver mcp connection ended: {kind}", kind=type(exc).__name__)
        finally:
            self._closing.set()
            if not self._ready.done():
                self._ready.cancel()


def _unavailable() -> ComputerError:
    return ComputerError("driver_unavailable", "Cua Driver did not answer on the host")


@dataclass
class _Host:
    """Everything running for one driver executable on one event loop."""

    driver: Driver
    daemon: CuaDaemon
    loop: asyncio.AbstractEventLoop
    sessions: dict[str, _Session] = field(default_factory=dict[str, _Session])
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    entry: dict[str, object] | None = None
    catalog: dict[str, types.Tool] = field(default_factory=dict[str, types.Tool])


_hosts: dict[Path, _Host] = {}


def host_for(settings: Settings) -> _Host:
    """The supervised driver for the current settings; ``not_installed`` without one."""
    driver = resolve_driver(settings)
    if driver is None:
        raise ComputerError("not_installed", missing_message(settings))
    loop = asyncio.get_running_loop()
    found = _hosts.get(driver.path)
    if found is None or found.loop is not loop:
        sessions: dict[str, _Session] = {}

        def retire() -> None:
            # A proxy left without its daemon could start an unsupervised one on macOS.
            for session in sessions.values():
                session.retire()

        idle = settings.computer.idle_stop.total_seconds()
        daemon = CuaDaemon(driver.path, idle_stop=idle, on_stop=retire)
        found = _Host(driver, daemon, loop, sessions)
        _hosts[driver.path] = found
    return found


async def close_computer() -> None:
    """Stop every driver process the host started (host shutdown)."""
    hosts = list(_hosts.values())
    _hosts.clear()
    forget_all()
    for host in hosts:
        if host.loop is not asyncio.get_running_loop():
            continue
        for session in list(host.sessions.values()):
            await session.close()
        await host.daemon.stop()


async def mcp_entry(driver: Driver) -> dict[str, object]:
    """The ``cua-driver`` server entry, as ``cua-driver mcp-config`` gives it.

    Only its arguments are taken: the command is always the driver the host resolved.
    """
    code, text = await run_driver(driver.path, "mcp-config")
    try:
        servers = body(body(json.loads(text)).get("mcpServers")) if code == 0 else {}
    except ValueError:
        servers = {}
    args = body(servers.get("cua-driver")).get("args")
    if not isinstance(args, list):
        raise _unavailable()
    return {"command": str(driver.path), "args": [str(a) for a in cast("list[object]", args)]}


async def check_driver(settings: Settings) -> None:
    """Raise ``not_installed``, ``permission_denied`` or ``driver_unavailable``."""
    driver = resolve_driver(settings)
    if driver is None:
        raise ComputerError("not_installed", missing_message(settings))
    report = await examine(driver.path)
    if report.status == "permission_denied":
        raise ComputerError("permission_denied", report.message)
    if report.status != "ok":
        raise ComputerError("driver_unavailable", report.message)


async def _client(host: _Host, agent_id: str) -> ClientSession:
    """This agent's driver connection. One each, so element tokens are never shared."""
    # First: on macOS ``cua-driver mcp`` would start its own daemon outside sevn's control.
    await host.daemon.ensure_started()
    async with host.lock:
        session = host.sessions.get(agent_id)
        if session is not None and (
            not session.alive or session.generation != host.daemon.generation
        ):
            host.sessions.pop(agent_id, None)
            await session.close()
            session = None
        if session is None:
            if host.entry is None:
                host.entry = await mcp_entry(host.driver)
            session = _Session(host.entry, host.daemon.generation)
            host.sessions[agent_id] = session
    return await session.client()


async def catalog(settings: Settings, agent_id: str) -> dict[str, types.Tool]:
    """The driver tools a bot may use, with upstream names and without hidden arguments.

    The first use checks the driver and asks it; later turns reuse the answer and start
    nothing until a tool is called.
    """
    host = host_for(settings)
    if host.catalog:
        return host.catalog
    await host.daemon.ensure_started()
    await check_driver(settings)
    try:
        async with asyncio.timeout(_CONNECT_S):
            listed = await (await _client(host, agent_id)).list_tools()
    except ComputerError:
        raise
    except Exception as exc:
        raise _unavailable() from exc
    found = {tool.name: _offered(tool) for tool in listed.tools}
    host.catalog = {name: found[name] for name in TOOLS if name in found}
    return host.catalog


def _offered(tool: types.Tool) -> types.Tool:
    schema = dict(cast("Args", tool.input_schema))
    properties = body(schema.get("properties"))
    schema["properties"] = {
        name: value for name, value in properties.items() if not hidden_arg(tool.name, name)
    }
    required = schema.get("required")
    if isinstance(required, list):
        names = cast("list[object]", required)
        schema["required"] = [name for name in names if not hidden_arg(tool.name, str(name))]
    return types.Tool(name=tool.name, description=tool.description, input_schema=schema)


def accepted_args(tool: types.Tool) -> frozenset[str]:
    return frozenset(body(cast("Args", tool.input_schema).get("properties")))


# --- results -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActionResult:
    """A driver result, filtered and redacted."""

    value: object
    images: tuple[types.ImageContent, ...] = ()


def payload_of(result: types.CallToolResult) -> Args | None:
    """The structured result, or the JSON object in its text."""
    if result.structured_content is not None:
        return dict(cast("Args", result.structured_content))
    try:
        loaded: object = json.loads(_result_text(result))
    except ValueError:
        return None
    return cast("Args", loaded) if isinstance(loaded, dict) else None


def _result_text(result: types.CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, types.TextContent))


def present(
    tool: str,
    args: Args,
    accepted: frozenset[str],
    result: types.CallToolResult,
    memory: ScreenMemory,
) -> ActionResult:
    """Learn from a result, then return what the model may see of it."""
    payload = payload_of(result)
    images = tuple(b for b in result.content if isinstance(b, types.ImageContent))
    if payload is None:
        return ActionResult(redact_tool_result(_result_text(result)), images)
    memory.learn(args, payload)
    if caps.host_wayland_partial():
        payload = x11_windows(payload)
    if adds_elements(tool, args, accepted) and "tree_markdown" in payload:
        payload.pop("elements", None)
    return ActionResult(redact_tool_result(payload), images)


# --- calls ---------------------------------------------------------------------


async def run_action(bot_id: str, agent_id: str, tool: str, args: Args) -> ActionResult:
    """Run one driver tool for a bot. The caller has settled :func:`policy.risk`."""
    from sevn.tools.case_guard import in_case, not_run

    if in_case(agent_id):
        raise ComputerError("disabled", not_run(tool))
    _, settings = await require_enabled(bot_id)
    control.require_not_paused(bot_id)
    offered = (await catalog(settings, agent_id)).get(tool)
    if offered is None:
        raise ComputerError("unknown_tool", f"{tool} is not an available computer tool")
    host = host_for(settings)
    memory = memory_for(agent_id)
    accepted = accepted_args(offered)
    with host.daemon.hold():
        client = await _client(host, agent_id)
        action_id = await begin(bot_id, agent_id, tool, args, memory)
        status = "interrupted"
        try:
            # The user may have taken control while the call was being prepared.
            control.require_not_paused(bot_id)
        except ComputerError:
            await asyncio.shield(finish(action_id, status, args, memory))
            raise
        try:
            async with asyncio.timeout(_CALL_S):
                result = await client.call_tool(tool, shape_args(tool, args, accepted))
            status = "error" if result.is_error else "ok"
            # A driver error can quote window titles and typed password text; the model
            # gets a fixed notice instead, as Claude does through mcp_filter.
            shown = None if result.is_error else present(tool, args, accepted, result, memory)
        except Exception as exc:
            status = "error"
            logger.warning("computer action failed: {kind}", kind=type(exc).__name__)
            if (session := host.sessions.get(agent_id)) is not None:
                session.retire()
            raise _unavailable() from exc
        finally:
            await asyncio.shield(finish(action_id, status, args, memory))
    if shown is None:
        raise ComputerError("action_failed", FAILED_NOTICE)
    return shown
