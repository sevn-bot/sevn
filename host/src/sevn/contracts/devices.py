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


class DeviceUploadParams(BaseModel):
    """One ``device.upload`` request (plan 0085 D4, D10); ``data`` is standard base64.

    Without ``upload_id`` it starts an upload for ``call_id`` (``name`` and ``mime``
    required); with it, ``data`` is appended. ``more=false`` finishes the upload.
    """

    model_config = ConfigDict(extra="forbid")

    call_id: str
    data: str
    name: str | None = None
    mime: str | None = None
    more: bool = False
    upload_id: str | None = None
    op_id: str | None = None


class DeviceUploadResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Set once the upload is finished; the id goes into ``device.result.attachment_ids``.
    attachment_id: str | None = None
    # Bytes received so far (the whole file once finished).
    size: int
    # Set for a chunked upload (``more=true`` on the first request).
    upload_id: str | None = None


class CardOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str


class DeviceGrantCard(BaseModel):
    """The owner card for a device call without a grant (D3): Allow once / Always / Deny."""

    model_config = ConfigDict(extra="forbid")

    text: str
    options: list[CardOption]
    device_id: str
    cap: str
    risk: str
