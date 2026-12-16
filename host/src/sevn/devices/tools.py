"""``device.*`` tools: a bot uses a paired device's capabilities (plan 0085 D1, D5).

``device.list`` names the online devices and what they offer. Every other tool
is one D1 action, takes the target ``device`` id, and runs in this order:
validate, offline check (``device_offline`` before any card), the owner's grant
or an approval, then the route to the device's newest live session. The device
still checks its own toggle and OS permission and may refuse (Global convention 11).

A call that resumes after approval runs even when its tool is no longer offered (D11b): an
offline or revoked device answers ``device_offline``, an online one decides for itself.

Each routed call writes one ``audit_log`` row with the device, bot, capability and
outcome only: no argument values, no result data, no media.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai import ApprovalRequired, RunContext

from sevn.contracts.errors import JsonObject, ProtocolError
from sevn.control import audit
from sevn.devices import cards, router, uploads
from sevn.devices.caps import stored_caps
from sevn.devices.grants import live_grant
from sevn.devices.router import DeviceCallError
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.sandbox.policy import allow_all_enabled
from sevn.secrets.redact_tools import redact_tool_result
from sevn.store.models import Device
from sevn.tools.registry import TurnDeps, register_toolset

if TYPE_CHECKING:
    from sevn.protocol.hub import Hub

type Risk = Literal["low", "medium", "high"]
type Decision = Literal["allow", "ask", "card"]

LIST_TOOL = "device.list"
# A.4 approval floors: these ask on every call, even with a grant and under ``auto``.
FLOORS: frozenset[str] = frozenset({"device.shell.run", "device.files.read"})
_CLIP_MAX_S = 10
_SHELL_MAX_S = 120


class _Call(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device: str = Field(description="The device id, from device.list.")


class CameraPhoto(_Call):
    """Take one photo with the device's camera. The photo comes back as an attachment."""

    facing: Literal["user", "environment"] | None = None


class CameraClip(_Call):
    """Record a short video clip (at most 10 seconds). The clip comes back as an attachment."""

    seconds: int = Field(ge=1, le=_CLIP_MAX_S)
    facing: Literal["user", "environment"] | None = None


class LocationGet(_Call):
    """Get the device's location: coarse (about 1 km) unless the owner granted precise."""

    precise: bool = Field(
        default=False, description="Ignored: precision comes from the owner's grant."
    )


class NotifySend(_Call):
    """Show a notification on the device; returns the chosen action, or ``timeout``."""

    title: str = Field(min_length=1, max_length=120)
    body: str = Field(max_length=1000)
    actions: list[str] | None = Field(default=None, max_length=4)


class ScreenCapture(_Call):
    """Take one screenshot of a desktop device."""


class FilesPick(_Call):
    """Ask the user to pick a file on the device; it comes back as an attachment."""

    prompt: str = Field(max_length=200)
    types: list[str] | None = None


class FilesRead(_Call):
    """Read a file (at most 10 MB) inside a folder the user granted on that device."""

    path: str = Field(min_length=1)


class ShellRun(_Call):
    """Run a shell command on a desktop device after its user agrees (at most 120 s)."""

    command: str = Field(min_length=1)
    timeout_s: int = Field(default=60, ge=1, le=_SHELL_MAX_S)


class ContactsSearch(_Call):
    """Search the device's contacts (Apple devices)."""

    query: str = Field(min_length=1)


class CalendarList(_Call):
    """List calendar events in a range on the device (Apple devices)."""

    range: str = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class _Spec:
    cap: str
    action: str
    params: type[_Call]


# D1: one tool per capability action.
_TOOLS: dict[str, _Spec] = {
    f"{spec.cap}.{spec.action}": spec
    for spec in (
        _Spec("device.camera", "photo", CameraPhoto),
        _Spec("device.camera", "clip", CameraClip),
        _Spec("device.location", "get", LocationGet),
        _Spec("device.notify", "send", NotifySend),
        _Spec("device.screen", "capture", ScreenCapture),
        _Spec("device.files", "pick", FilesPick),
        _Spec("device.files", "read", FilesRead),
        _Spec("device.shell", "run", ShellRun),
        _Spec("device.contacts", "search", ContactsSearch),
        _Spec("device.calendar", "list", CalendarList),
    )
}


def risk_of(name: str, *, precise: bool = False) -> Risk:
    """A.4 risk of one device tool."""
    if name in FLOORS:
        return "high"
    if name == "device.location.get":
        return "high" if precise else "medium"
    if name == "device.notify.send":
        return "low"
    return "medium"


def decide(name: str, *, granted: bool, bot_policy: str, host_allow_all: bool) -> Decision:
    """No grant: the owner card. A grant is the owner's standing yes, except for the
    floors, which ask under every bot policy until the host-wide ``allow_all``."""
    _ = bot_policy  # a bot's own policy never lowers a device floor (A.4)
    if not granted:
        return "card"
    if name in FLOORS and not host_allow_all:
        return "ask"
    return "allow"


def toolset(deps: TurnDeps) -> dict[str, object]:
    """``device.list`` plus the tools of every capability an online device offers."""
    hub = _hub()
    offered: set[str] = set()
    if hub is not None:
        for device_id in hub.online_device_ids():
            offered.update(_offered(hub, device_id))
    tools: dict[str, object] = {LIST_TOOL: _list_tool(deps)}
    for name, spec in _TOOLS.items():
        if spec.cap in offered:
            tools[name] = _action_tool(deps, name, spec)
    return tools


def every_tool(deps: TurnDeps) -> dict[str, object]:
    """All action tools, offered or not, for the calls an approval resumes (D11b)."""
    return {name: _action_tool(deps, name, spec) for name, spec in _TOOLS.items()}


async def invoke(
    deps: TurnDeps, name: str, args: dict[str, object], *, approved: bool = False
) -> dict[str, object]:
    """Run one device tool for ``deps.bot_id``.

    ``approved`` is set when the owner already answered this call's card or prompt.
    Raises ``DomainError`` for a bad call, ``ApprovalRequired`` when the owner must
    answer first, and ``DeviceCallError`` when the device is offline, refuses or
    does not answer.
    """
    if name == LIST_TOOL:
        return await _list_devices()
    spec = _TOOLS.get(name)
    if spec is None:
        raise DomainError("invalid_params", f"unknown device tool: {name}")
    try:
        params = spec.params.model_validate(args)
    except ValidationError as exc:
        raise DomainError("invalid_params", _invalid(exc)) from None
    device_id = params.device
    device_name, revoked = await _device(device_id)
    if revoked and not approved:
        raise DomainError("not_found", f"device not found: {device_id}")
    hub = _hub()
    if revoked or hub is None or not hub.device_peers(device_id):
        await _audit(deps, name, spec, device_id, "device_offline")
        raise DeviceCallError("device_offline", f"device {device_id} is offline")
    grant = await live_grant(device_id, deps.bot_id, spec.cap)
    precise = grant is not None and grant.options.get("precise") is True
    if not approved:
        bot = await BotService().get(deps.bot_id)
        decision = decide(
            name,
            granted=grant is not None,
            bot_policy=bot.approval_policy,
            host_allow_all=allow_all_enabled(),
        )
        risk = risk_of(name, precise=precise)
        if decision == "card":
            raise ApprovalRequired(
                metadata=cards.card(
                    bot_name=bot.name,
                    device_name=device_name,
                    device_id=device_id,
                    cap=spec.cap,
                    risk=risk,
                )
            )
        if decision == "ask":
            raise ApprovalRequired(metadata={"device_id": device_id, "cap": spec.cap, "risk": risk})
    call_args = cast(
        "JsonObject", params.model_dump(mode="json", exclude={"device"}, exclude_none=True)
    )
    if spec.cap == "device.location":
        # D1: the grant decides precision; the bot cannot ask its way to it.
        call_args["precise"] = precise
    try:
        result = await router.call(
            hub,
            device_id=device_id,
            cap=spec.cap,
            action=spec.action,
            args=call_args,
            bot_id=deps.bot_id,
            turn_id=deps.turn_id,
        )
    except DeviceCallError as exc:
        await _audit(deps, name, spec, device_id, exc.code)
        if exc.code == "device_timeout" and name == "device.notify.send":
            return {"data": {"action": "timeout"}, "attachment_ids": [], "attachments": []}
        raise
    except asyncio.CancelledError:
        # D11c: the call reached the device, so a cancelled turn still leaves its row.
        await _audit(deps, name, spec, device_id, "cancelled")
        raise
    await _audit(deps, name, spec, device_id, "ok")
    attachment_ids = list(result.attachment_ids or [])
    # D4: describe only what the device really uploaded for this call; the path is in the
    # bot's workspace, so the model can open the file.
    stored = {record.id: record for record in await uploads.for_call(result.call_id)}
    attachments: list[dict[str, object]] = [
        {
            "id": record.id,
            "name": record.name,
            "mime": record.mime,
            "size": record.size,
            "path": record.path,
        }
        for record in (stored.get(attachment_id) for attachment_id in attachment_ids)
        if record is not None
    ]
    return {
        "data": redact_tool_result(dict(result.data or {})),
        "attachment_ids": attachment_ids,
        "attachments": attachments,
    }


def _hub() -> Hub | None:
    from sevn.runtime.worker import current

    worker = current()
    return None if worker is None else worker.hub


def _offered(hub: Hub, device_id: str) -> tuple[str, ...]:
    """What the device's newest live session offers; calls go to that session."""
    peers = hub.device_peers(device_id)
    return peers[0].device_caps if peers else ()


async def _list_devices() -> dict[str, object]:
    hub = _hub()
    online = [] if hub is None else hub.online_device_ids()
    devices: list[dict[str, object]] = []
    if hub is None or not online:
        return {"devices": devices}
    async with open_session() as session:
        for device_id in online:
            row = await session.get(Device, device_id)
            if row is None or row.revoked_at is not None:
                continue
            caps = list(_offered(hub, device_id)) or stored_caps(row.caps)
            devices.append({"id": row.id, "name": row.name, "platform": row.platform, "caps": caps})
    return {"devices": devices}


async def _device(device_id: str) -> tuple[str, bool]:
    """The device's name and whether it is revoked; an unknown id is ``not_found``."""
    async with open_session() as session:
        row = await session.get(Device, device_id)
        if row is None:
            raise DomainError("not_found", f"device not found: {device_id}")
        return row.name, row.revoked_at is not None


async def _audit(deps: TurnDeps, name: str, spec: _Spec, device_id: str, outcome: str) -> None:
    async with open_session() as session:
        audit.append(
            session,
            name,
            actor="bot",
            device_id=device_id,
            bot_id=deps.bot_id,
            detail={"cap": spec.cap},
            outcome=outcome,
        )
        await session.commit()


def _invalid(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else str(err["msg"]))
    return "invalid arguments: " + "; ".join(parts)


def _list_tool(deps: TurnDeps) -> Callable[[], Awaitable[object]]:
    _ = deps

    async def device_list() -> object:
        """List the paired devices that are online now and the capabilities each offers."""
        return await _list_devices()

    return device_list


def _action_tool(
    deps: TurnDeps, name: str, spec: _Spec
) -> Callable[[RunContext[None], _Call], Awaitable[object]]:
    async def run(ctx: RunContext[None], call: _Call) -> object:
        try:
            return await invoke(
                deps,
                name,
                call.model_dump(mode="json", exclude_none=True),
                approved=ctx.tool_call_approved,
            )
        except (DomainError, ProtocolError) as exc:
            return f"{exc.code}: {exc.message}"

    # Pydantic AI reads the schema from the one model parameter, flattened.
    run.__annotations__ = {"ctx": RunContext[None], "call": spec.params, "return": object}
    run.__doc__ = spec.params.__doc__
    run.__name__ = name.replace(".", "_")
    return run


register_toolset(
    "devices",
    toolset,
    set(),
    deferred={LIST_TOOL, *_TOOLS},
    contextual=set(_TOOLS),
    resumed=every_tool,
)
