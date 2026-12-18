"""Send one device call to a device's live session and wait for its answer (plan 0085 D4).

A call goes to the newest live session of the device. Nothing is queued: with
no live session the call fails at once with ``device_offline``, and a session
that closes mid-call fails its calls the same way. A ``device.result`` counts
only when it comes back on the session the call went to, with a ``call_id``
that is still waiting; anything else is ignored. The device decides last: a
refusal comes back as ``device_refused`` with the device's reason.

When the host stops waiting (timeout, or the turn was cancelled), that session gets one
``device.cancel`` so the device can drop the call (D11d).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from sevn.contracts.errors import ErrorCode, JsonObject, ProtocolError
from sevn.contracts.frames import DeviceCall, DeviceCancel, DeviceResult, dump
from sevn.domain.ids import new_id
from sevn.protocol.hub import DevicePeer, Hub

DEFAULT_TIMEOUT_S = 60.0
# D4: per-action waits; read at call time.
TIMEOUTS: dict[tuple[str, str], float] = {
    ("device.notify", "send"): 600.0,
    ("device.files", "pick"): 300.0,
}
_REASON_LIMIT = 80


class DeviceCallError(ProtocolError):
    """``device_offline``, ``device_refused`` (``data = {"reason": …}``) or ``device_timeout``."""

    def __init__(self, code: ErrorCode, message: str, data: JsonObject | None = None) -> None:
        super().__init__(code, message, data)


@dataclass(slots=True)
class PartialUpload:
    """An unfinished chunked ``device.upload`` (D10). It lives only while its call waits."""

    upload_id: str
    name: str
    mime: str
    data: bytearray = field(default_factory=bytearray)


@dataclass(frozen=True, slots=True)
class Outstanding:
    """A sent ``device.call`` that has no ``device.result`` yet."""

    call_id: str
    device_id: str
    bot_id: str
    turn_id: str
    peer: DevicePeer
    result: asyncio.Future[DeviceResult]
    uploads: dict[str, PartialUpload] = field(default_factory=dict[str, PartialUpload])


_waiting: dict[str, Outstanding] = {}


def timeout_for(cap: str, action: str) -> float:
    return TIMEOUTS.get((cap, action), DEFAULT_TIMEOUT_S)


async def call(
    hub: Hub,
    *,
    device_id: str,
    cap: str,
    action: str,
    args: JsonObject,
    bot_id: str,
    turn_id: str,
    timeout_s: float | None = None,
) -> DeviceResult:
    """Run ``cap.action`` on the device; the result is ``ok`` or this raises ``DeviceCallError``."""
    call_id = new_id("dcall_")
    frame = dump(
        DeviceCall(
            t="device.call",
            call_id=call_id,
            cap=cap,
            action=action,
            args=args,
            bot_id=bot_id,
            turn_id=turn_id,
        )
    )
    waiting: asyncio.Future[DeviceResult] = asyncio.get_running_loop().create_future()
    for peer in hub.device_peers(device_id):
        # Register first: the answer may arrive before ``send_device_frame`` returns.
        _waiting[call_id] = Outstanding(
            call_id=call_id,
            device_id=device_id,
            bot_id=bot_id,
            turn_id=turn_id,
            peer=peer,
            result=waiting,
        )
        if peer.send_device_frame(frame):
            target = peer
            break
        del _waiting[call_id]
    else:
        raise DeviceCallError("device_offline", f"device {device_id} is offline")
    wait = timeout_for(cap, action) if timeout_s is None else timeout_s
    try:
        result = await asyncio.wait_for(waiting, wait)
    except TimeoutError:
        raise DeviceCallError(
            "device_timeout", f"device {device_id} did not answer in {wait:g} s"
        ) from None
    finally:
        _waiting.pop(call_id, None)
        # ``wait_for`` cancels the future only when it gives up on it: an answer or a closed
        # session settles it instead, and then there is nothing to cancel.
        if waiting.cancelled():
            target.send_device_frame(dump(DeviceCancel(t="device.cancel", call_id=call_id)))
    if result.ok:
        return result
    reason = _reason(result)
    raise DeviceCallError("device_refused", f"the device refused: {reason}", {"reason": reason})


def outstanding(call_id: str, peer: object) -> Outstanding | None:
    """The call ``peer`` may still answer (and upload for), or ``None``."""
    waiting = _waiting.get(call_id)
    if waiting is None or waiting.peer is not peer or waiting.result.done():
        return None
    return waiting


def resolve(peer: DevicePeer, result: DeviceResult) -> None:
    """A session received ``device.result``; settle the call it answers, if any.

    Its unfinished uploads are discarded: nothing of them is stored.
    """
    waiting = outstanding(result.call_id, peer)
    if waiting is None:
        return
    waiting.uploads.clear()
    waiting.result.set_result(result)


def drop(peer: DevicePeer) -> None:
    """A device session closed: every call still waiting on it is ``device_offline``."""
    for call_id, waiting in list(_waiting.items()):
        if waiting.peer is peer and not waiting.result.done():
            waiting.uploads.clear()
            waiting.result.set_exception(
                DeviceCallError("device_offline", f"the device went offline during {call_id}")
            )


def _reason(result: DeviceResult) -> str:
    error = result.error
    if error is None:
        return "unknown"
    raw = error.data.get("reason") if error.data is not None else None
    reason = raw if isinstance(raw, str) and raw != "" else error.message
    return reason[:_REASON_LIMIT] or "unknown"
