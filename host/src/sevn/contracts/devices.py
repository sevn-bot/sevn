"""Device capabilities and owner grants on the wire (plan 0085 D1-D3, spec §10.4, A.1)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from sevn.contracts.errors import JsonObject

# D1: the capabilities a client device may offer, as advertised in ``hello.caps``.
type DeviceCap = Literal[
    "device.camera",
    "device.location",
    "device.notify",
    "device.screen",
    "device.files",
    "device.shell",
    "device.contacts",
    "device.calendar",
]

DEVICE_CAPS: tuple[str, ...] = get_args(DeviceCap.__value__)


class DeviceGrantRecord(BaseModel):
    """An owner's grant letting one bot use one capability of one device (D3)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    device_id: str
    bot_id: str
    cap: str
    options: JsonObject = Field(default_factory=dict)
    granted_at: datetime
    revoked_at: datetime | None


class DeviceGrantsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str | None = None
    bot_id: str | None = None


class DeviceGrantsListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grants: list[DeviceGrantRecord]


class DeviceGrantParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    bot_id: str
    # The full ``device.<cap>`` name; anything outside ``DeviceCap`` is ``invalid_params``.
    cap: str
    options: JsonObject = Field(default_factory=dict)
    op_id: str | None = None


class DeviceGrantRevokeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    op_id: str | None = None
