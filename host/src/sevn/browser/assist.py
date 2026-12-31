"""Assist: the user takes over a bot's browser for a step the bot cannot do (plan 0060 D6).

``browser.assist(reason)`` shows a ``sevn.AssistCard`` surface in the conversation,
switches the bot's live view to interactive, and waits until the user presses
**Done** (``browser.assist.done``) or :data:`ASSIST_TIMEOUT_S` passes
(``assist_timeout``). A run nobody watches (a routine or webhook job) gets
``assist_unavailable`` at once.

Client input (``browser.input``) reaches CDP ``Input.dispatch*`` /
``Input.insertText`` only while the bot has a pending assist
(:func:`is_interactive`); :func:`dispatch_input` validates each event first.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, cast

from sqlalchemy import select

from sevn.browser.cdp import CDPMessage, CDPSession
from sevn.browser.element import KEYS
from sevn.browser.errors import BrowserError
from sevn.contracts.errors import JsonObject
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.genui.catalog import SEVN_CATALOG_ID
from sevn.genui.errors import SurfaceError
from sevn.genui.surfaces import render_surface
from sevn.log import logger, redact_string
from sevn.protocol.hub import Hub
from sevn.store.models import Job, Turn

# How long a bot waits for the user to finish an assist.
ASSIST_TIMEOUT_S: float = 30 * 60
ASSIST_TICK: Final[str] = "browser.assist"
SURFACE_PREFIX: Final[str] = "browser-assist-"
REASON_LIMIT: Final[int] = 300
# Screen control text/paste shares the 64 KiB input contract; browser.input itself keeps its
# 4096-character schema cap.
TEXT_LIMIT: Final[int] = 64 * 1024
KEY_LIMIT: Final[int] = 32
COORDINATE_LIMIT: Final[float] = 100_000.0
# Job origins that run without a user at the screen.
_UNATTENDED: Final[frozenset[str]] = frozenset({"routine", "routine_test", "webhook"})


@dataclass(slots=True)
class PendingAssist:
    """One assist waiting for the user."""

    assist_id: str
    bot_id: str
    agent_id: str
    reason: str
    finished: asyncio.Event = field(default_factory=asyncio.Event)


_pending: dict[str, PendingAssist] = {}


def pending_assists(bot_id: str) -> list[PendingAssist]:
    """The bot's assists still waiting for **Done**, oldest first."""
    return [item for item in _pending.values() if item.bot_id == bot_id]


def is_interactive(bot_id: str) -> bool:
    """Whether the user may drive the bot's browser now (an assist is pending)."""
    return any(item.bot_id == bot_id for item in _pending.values())


def finish_assist(assist_id: str) -> PendingAssist:
    """The user pressed **Done**: wake the waiting tool."""
    found = _pending.get(assist_id)
    if found is None:
        raise BrowserError("not_found", "assist not found")
    found.finished.set()
    return found


async def request_assist(
    *, bot_id: str, agent_id: str, turn_id: str, reason: str
) -> dict[str, object]:
    """Show the assist card, wait for **Done**, and return ``{"done": True}``."""
    text = redact_string(" ".join(reason.split()))
    if not text or len(text) > REASON_LIMIT:
        raise BrowserError(
            "invalid_params", f"reason must be 1 to {REASON_LIMIT} characters, e.g. 'Log in to …'"
        )
    if not turn_id or await _unattended(turn_id):
        raise BrowserError(
            "assist_unavailable",
            "no one is watching this run; tell the user this step needs them in the browser",
        )
    assist = PendingAssist(assist_id=new_id("asst_"), bot_id=bot_id, agent_id=agent_id, reason=text)
    hub = _hub()
    try:
        await render_surface(
            surface_id=SURFACE_PREFIX + assist.assist_id,
            agent_id=agent_id,
            turn_id=turn_id,
            messages=_card(SURFACE_PREFIX + assist.assist_id, text),
            hub=hub,
        )
    except SurfaceError as exc:
        logger.warning("assist card failed: {code}", code=exc.code)
        raise BrowserError("assist_unavailable", "the assist card could not be shown") from None
    _pending[assist.assist_id] = assist
    await _announce(hub, assist, open_=True)
    try:
        async with asyncio.timeout(ASSIST_TIMEOUT_S):
            await assist.finished.wait()
    except TimeoutError:
        minutes = max(1, round(ASSIST_TIMEOUT_S / 60))
        raise BrowserError(
            "assist_timeout", f"the user did not finish the assist within {minutes} minutes"
        ) from None
    finally:
        _pending.pop(assist.assist_id, None)
        await _announce(hub, assist, open_=False)
    return {"done": True}


def _card(surface_id: str, prompt: str) -> list[JsonObject]:
    return [
        {
            "version": "v0.9",
            "createSurface": {"surfaceId": surface_id, "catalogId": SEVN_CATALOG_ID},
        },
        {
            "version": "v0.9",
            "updateComponents": {
                "surfaceId": surface_id,
                "components": [{"id": "root", "component": "sevn.AssistCard", "prompt": prompt}],
            },
        },
    ]


async def _unattended(turn_id: str) -> bool:
    async with open_session() as session:
        turn = await session.get(Turn, turn_id)
        if turn is None:
            return True
        origins = await session.scalars(select(Job.origin).where(Job.id.in_(turn.job_ids)))
        return any(origin in _UNATTENDED for origin in origins)


def _hub() -> Hub | None:
    from sevn.runtime.worker import current

    worker = current()
    return worker.hub if worker is not None else None


async def _announce(hub: Hub | None, assist: PendingAssist, *, open_: bool) -> None:
    """Tell live clients an assist started or ended, so a Browser view can follow it."""
    if hub is None:
        return
    await hub.tick_now(
        ASSIST_TICK,
        {
            "bot_id": assist.bot_id,
            "assist_id": assist.assist_id,
            "reason": assist.reason,
            "open": open_,
        },
    )


def _coordinate(event: Mapping[str, object], name: str, *, default: float | None = None) -> float:
    value = event.get(name, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or abs(value) > COORDINATE_LIMIT
    ):
        raise BrowserError("invalid_params", f"input {name} must be a number")
    return float(value)


def _string(event: Mapping[str, object], name: str, limit: int) -> str:
    value = event.get(name)
    if not isinstance(value, str) or not value or len(value) > limit:
        raise BrowserError("invalid_params", f"input {name} must be 1 to {limit} characters")
    return value


def _key_spec(key: str) -> CDPMessage:
    known = KEYS.get(key)
    if known is not None:
        return dict(known)
    if len(key) == 1 and key.isprintable():
        return {"key": key, "text": key}
    return {"key": key}


def _mouse_button(value: object) -> str:
    if isinstance(value, str):
        name = value.lower()
        if name in {"left", "middle", "right", "back", "forward"}:
            return name
        if name.isdigit():
            value = int(name)
        else:
            return "left"
    number = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return {0: "left", 1: "middle", 2: "right", 3: "back", 4: "forward"}.get(number, "left")


def _click_count(event: Mapping[str, object]) -> int:
    value = event.get("clickCount", 1)
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3:
        raise BrowserError("invalid_params", "input clickCount must be an integer from 1 to 3")
    return value


def _key_modifiers(event: Mapping[str, object]) -> int:
    mods = event.get("mods")
    if not isinstance(mods, list):
        return 0
    bits = 0
    for raw in cast("list[object]", mods):
        if not isinstance(raw, str):
            continue
        name = raw.lower()
        if name in {"alt", "option", "opt"}:
            bits |= 1
        elif name in {"ctrl", "control"}:
            bits |= 2
        elif name in {"meta", "cmd", "command", "super"}:
            bits |= 4
        elif name == "shift":
            bits |= 8
    return bits


async def dispatch_input(session: CDPSession, event: Mapping[str, object]) -> None:
    """Send one client input event (frame coordinates in CSS pixels) to the page."""
    kind = event.get("type")
    if kind == "move":
        x, y = _coordinate(event, "x"), _coordinate(event, "y")
        moved: dict[str, object] = {"type": "mouseMoved", "x": x, "y": y}
        if event.get("button") is not None:
            button = _mouse_button(event.get("button"))
            moved["button"] = button
            moved["buttons"] = {
                "left": 1,
                "right": 2,
                "middle": 4,
                "back": 8,
                "forward": 16,
            }.get(button, 0)
        await session.send("Input.dispatchMouseEvent", moved)
    elif kind == "click":
        x, y = _coordinate(event, "x"), _coordinate(event, "y")
        for phase in ("mousePressed", "mouseReleased"):
            await session.send(
                "Input.dispatchMouseEvent",
                {"type": phase, "x": x, "y": y, "button": "left", "clickCount": 1},
            )
    elif kind in {"down", "up"}:
        x, y = _coordinate(event, "x"), _coordinate(event, "y")
        await session.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed" if kind == "down" else "mouseReleased",
                "x": x,
                "y": y,
                "button": _mouse_button(event.get("button")),
                "clickCount": _click_count(event),
            },
        )
    elif kind == "scroll":
        x, y = _coordinate(event, "x"), _coordinate(event, "y")
        dx = _coordinate(event, "dx", default=0)
        dy = _coordinate(event, "dy", default=0)
        await session.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy},
        )
    elif kind == "key":
        spec = _key_spec(_string(event, "key", KEY_LIMIT))
        modifiers = _key_modifiers(event)
        await session.send(
            "Input.dispatchKeyEvent", {"type": "keyDown", "modifiers": modifiers, **spec}
        )
        await session.send(
            "Input.dispatchKeyEvent", {"type": "keyUp", "modifiers": modifiers, **spec}
        )
    elif kind == "text":
        await session.send("Input.insertText", {"text": _string(event, "text", TEXT_LIMIT)})
    else:
        raise BrowserError(
            "invalid_params", "input type must be move, click, down, up, scroll, key or text"
        )


__all__ = [
    "ASSIST_TICK",
    "ASSIST_TIMEOUT_S",
    "PendingAssist",
    "dispatch_input",
    "finish_assist",
    "is_interactive",
    "pending_assists",
    "request_assist",
]
