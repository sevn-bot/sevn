"""The host "being viewed" indicator state and event (plan 0075 D6).

On macOS the Sevn.app host manager listens for ``screen.session`` events and
shows the always-on-top indicator window. Linux relies on the audit log and the
client banner because an Xvfb overlay is not possible.
"""

from __future__ import annotations

from sevn.protocol.hub import Hub

_active: dict[str, dict[str, object]] = {}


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
    if hub is not None:
        await hub.emit("screen.session", session_id, payload)


async def update(hub: Hub | None, session_id: str, *, control: bool) -> None:
    item = _active.get(session_id)
    if item is None:
        return
    item["control"] = control
    if hub is not None:
        await hub.emit(
            "screen.session",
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
    if hub is not None:
        await hub.emit(
            "screen.session",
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


__all__ = ["active", "hide", "show", "update"]
