"""Short-lived local approval of one remote device's exact proposed host profile."""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from sevn.config import HostControlSettings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.host_control import EffectiveProfile
from sevn.protocol.hub import Hub


@dataclass
class _Request:
    device: str
    digest: str
    expires: float
    confirmed: bool = False


_pending: WeakKeyDictionary[Hub, dict[str, _Request]] = WeakKeyDictionary()


def _requests(hub: Hub) -> dict[str, _Request]:
    pending = _pending.setdefault(hub, {})
    now = time.monotonic()
    for key in [key for key, req in pending.items() if req.expires <= now]:
        del pending[key]
    return pending


def require(
    hub: Hub,
    device: str | None,
    before: EffectiveProfile,
    after: EffectiveProfile,
    patch: HostControlSettings,
    code: str | None,
) -> None:
    if device is None:
        raise ProtocolError("forbidden", "remote owner device required")
    value = "\n".join(
        (
            before.model_dump_json(),
            after.model_dump_json(),
            patch.model_dump_json(exclude_unset=True),
        )
    )
    digest = hashlib.sha256(value.encode()).hexdigest()
    pending = _requests(hub)
    if code:
        req = pending.get(code)
        if (
            req
            and req.confirmed
            and req.device == device
            and secrets.compare_digest(req.digest, digest)
        ):
            del pending[code]
            return
        raise ProtocolError(
            "confirm_required", "host confirmation is missing, expired or for a different change"
        )
    for existing, req in tuple(pending.items()):
        if req.device == device:
            if req.digest == digest:
                raise ProtocolError(
                    "confirm_required", "confirm this change on the host", {"code": existing}
                )
            del pending[existing]
    issued = secrets.token_hex(6).upper()
    pending[issued] = _Request(device, digest, time.monotonic() + 300)
    raise ProtocolError("confirm_required", "confirm this change on the host", {"code": issued})


def confirm(hub: Hub, code: str) -> None:
    request = _requests(hub).get(code)
    if request is None:
        raise ProtocolError("not_found", "confirmation expired or does not exist")
    request.confirmed = True
