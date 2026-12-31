"""The host "being viewed" indicator state and event (plan 0075 D6).

On macOS the Sevn.app host manager listens for ``screen.session`` events and
shows the always-on-top indicator window. Linux relies on the audit log and the
client banner because an Xvfb overlay is not possible.
"""

from __future__ import annotations

from sevn.log import logger
from sevn.protocol.hub import Hub

_active: dict[str, dict[str, object]] = {}


async def emit_event(hub: Hub | None, session_id: str, payload: dict[str, object]) -> None:
    if hub is None:
        return
    try:
        await hub.emit("screen.session", session_id, payload)
    except Exception:  # noqa: BLE001 — indicator broadcasts are best-effort
        logger.warning("screen indicator event failed: {session_id}", session_id=session_id)


def active() -> list[dict[str, object]]:
    return [dict(item) for item in _active.values()]


async def show(
    hub: Hub | None,
    *,
    session_id: str,
    bot_id: str,
    source: str,
    mode: str,
    control: bool = False,
) -> None:
    payload: dict[str, object] = {
        "session_id": session_id,
        "bot_id": bot_id,
        "source": source,
        "mode": mode,
        "control": control,
        "open": True,
    }
    _active[session_id] = {
        "session_id": session_id,
        "bot_id": bot_id,
        "source": source,
        "mode": mode,
        "control": control,
    }
    await emit_event(hub, session_id, payload)


async def update(hub: Hub | None, session_id: str, *, control: bool) -> None:
    item = _active.get(session_id)
    if item is None:
        return
    item["control"] = control
    await emit_event(
        hub,
        session_id,
        {
            "session_id": session_id,
            "bot_id": item["bot_id"],
            "source": item["source"],
            "mode": item["mode"],
            "control": control,
            "open": True,
        },
    )


async def hide(hub: Hub | None, session_id: str) -> None:
    item = _active.pop(session_id, None)
    if item is None:
        return
    await emit_event(
        hub,
        session_id,
        {
            "session_id": session_id,
            "bot_id": item["bot_id"],
            "source": item["source"],
            "mode": item["mode"],
            "control": False,
            "open": False,
        },
    )


__all__ = ["active", "emit_event", "hide", "show", "update"]
