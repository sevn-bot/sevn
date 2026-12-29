"""Audit rows and events for screen sessions (plan 0075 D6)."""

from __future__ import annotations

from sevn.control import audit as control_audit
from sevn.domain.session import open_session
from sevn.protocol.hub import Hub
from sevn.store.models import AuditRow


async def record(
    hub: Hub | None,
    action: str,
    *,
    session_id: str,
    bot_id: str,
    device_id: str | None,
    source: str | None = None,
    mode: str | None = None,
) -> AuditRow | None:
    """Append the durable audit row and emit the ``audit`` event.

    Detail carries only session metadata, never input text or captured pixels.
    """
    row: AuditRow | None = None
    try:
        async with open_session() as session:
            detail: dict[str, str] = {"session_id": session_id, "bot_id": bot_id}
            if source is not None:
                detail["source"] = source
            if mode is not None:
                detail["mode"] = mode
            row = control_audit.append(
                session,
                action,
                device_id=device_id,
                bot_id=bot_id,
                detail=detail,
            )
            row.session_id = session_id
            await session.commit()
        if hub is not None:
            payload: dict[str, object] = {
                "action": action,
                "session_id": session_id,
                "bot_id": bot_id,
                "device_id": device_id,
            }
            if source is not None:
                payload["source"] = source
            if mode is not None:
                payload["mode"] = mode
            await hub.emit("audit", session_id, payload)
    except Exception:  # noqa: BLE001 — audit storage/event failures are logged, never fail input
        from sevn.log import logger

        logger.warning("screen audit failed: {action}", action=action)
    return row


__all__ = ["record"]
