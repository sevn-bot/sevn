"""Protocol frames (spec §3.0.1, D5)."""

from __future__ import annotations

import json
from typing import Annotated, Literal, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from sevn.contracts.errors import ErrorBody, JsonObject, ProtocolError

# `auth` is two frames that share `t`. A callable tag keeps both in one union.
_Proto = Annotated[list[int], Field(min_length=2, max_length=2)]


class FrameError(ProtocolError):
    """A text frame is not a known, valid frame."""

    def __init__(self, message: str) -> None:
        super().__init__("protocol_error", message)


class _Frame(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Hello(_Frame):
    t: Literal["hello"]
    proto: _Proto
    client: str
    device: str
    last_seq: int
    caps: list[str]
    # The WebSocket URL's origin as the client dialled it (plan 0055 D3).
    origin: str | None = None


class Challenge(_Frame):
    t: Literal["challenge"]
    nonce: str
    host: str
    host_sig: str


class AuthToken(_Frame):
    t: Literal["auth"]
    token: str


class AuthDevice(_Frame):
    t: Literal["auth"]
    device_sig: str


class PairComplete(_Frame):
    """A new device proves a one-time pairing ticket (plan 0055 D1)."""

    t: Literal["pair.complete"]
    ticket: str
    device_pubkey_ed25519: str
    device_pubkey_x25519: str | None = None
    device_name: str
    platform: str


class Paired(_Frame):
    """The host stored the device; it reconnects and authenticates next."""

    t: Literal["paired"]
    device_id: str
    host_id: str
    host_pubkey: str
    scope: Literal["owner", "member", "read_only"]
    # Plan 0080 D7: the host's X25519 push key for this host's envelope v1.
    host_push_pubkey: str | None = None


class Welcome(_Frame):
    t: Literal["welcome"]
    proto: int
    host_seq: int
    caps: list[str]


class Req(_Frame):
    t: Literal["req"]
    id: str
    m: str
    p: JsonObject


class Res(_Frame):
    t: Literal["res"]
    id: str
    r: JsonObject | None = None
    e: ErrorBody | None = None

    @model_validator(mode="after")
    def _exactly_one_body(self) -> Res:
        if (self.r is None) == (self.e is None):
            raise ValueError("res requires exactly one of r or e")
        return self


class Evt(_Frame):
    t: Literal["evt"]
    s: int
    k: str
    d: JsonObject


class Tick(_Frame):
    t: Literal["tick"]
    k: str
    d: JsonObject


class DeviceCaps(_Frame):
    """A paired device replaces the capabilities it offers (plan 0085 D2)."""

    t: Literal["device.caps"]
    caps: list[str]


class DeviceCall(_Frame):
    """The host asks one live session of a device to run one action (plan 0085 D4)."""

    t: Literal["device.call"]
    call_id: str
    # The full ``device.<cap>`` name.
    cap: str
    action: str
    args: JsonObject
    bot_id: str
    turn_id: str


class DeviceResult(_Frame):
    """The device answers one ``device.call``; a refusal is ``ok: false`` with ``error``."""

    t: Literal["device.result"]
    call_id: str
    ok: bool
    data: JsonObject | None = None
    attachment_ids: list[str] | None = None
    error: ErrorBody | None = None


class DeviceCancel(_Frame):
    """The host stopped waiting for a ``device.call``: drop it and answer nothing (D11d)."""

    t: Literal["device.cancel"]
    call_id: str


class StreamOpen(_Frame):
    t: Literal["stream.open"]
    stream_id: UUID
    kind: str = Field(min_length=1, max_length=80)
    meta: JsonObject


class StreamClose(_Frame):
    t: Literal["stream.close"]
    stream_id: UUID
    reason: str = Field(max_length=120)


def _frame_tag(value: object) -> str:
    if isinstance(value, AuthToken):
        return "auth_token"
    if isinstance(value, AuthDevice):
        return "auth_device"
    if isinstance(value, BaseModel):
        tag = getattr(value, "t", None)
        return tag if isinstance(tag, str) else ""
    fields = _object_dict(value)
    if fields is None:
        return ""
    raw = fields.get("t")
    tag = raw if isinstance(raw, str) else ""
    if tag != "auth":
        return tag
    if "device_sig" in fields and "token" not in fields:
        return "auth_device"
    return "auth_token"


def _object_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast("dict[str, object]", value)


Frame = Annotated[
    Annotated[Hello, Tag("hello")]
    | Annotated[Challenge, Tag("challenge")]
    | Annotated[AuthToken, Tag("auth_token")]
    | Annotated[AuthDevice, Tag("auth_device")]
    | Annotated[PairComplete, Tag("pair.complete")]
    | Annotated[Paired, Tag("paired")]
    | Annotated[Welcome, Tag("welcome")]
    | Annotated[Req, Tag("req")]
    | Annotated[Res, Tag("res")]
    | Annotated[Evt, Tag("evt")]
    | Annotated[Tick, Tag("tick")]
    | Annotated[DeviceCaps, Tag("device.caps")]
    | Annotated[DeviceCall, Tag("device.call")]
    | Annotated[DeviceResult, Tag("device.result")]
    | Annotated[DeviceCancel, Tag("device.cancel")]
    | Annotated[StreamOpen, Tag("stream.open")]
    | Annotated[StreamClose, Tag("stream.close")],
    Discriminator(_frame_tag),
]

FRAME_MODELS: tuple[type[BaseModel], ...] = (
    Hello,
    Challenge,
    AuthToken,
    AuthDevice,
    PairComplete,
    Paired,
    Welcome,
    Req,
    Res,
    Evt,
    Tick,
    DeviceCaps,
    DeviceCall,
    DeviceResult,
    DeviceCancel,
    StreamOpen,
    StreamClose,
)

_ADAPTER: TypeAdapter[Frame] = TypeAdapter(Frame)


def parse(text: str) -> Frame:
    try:
        return _ADAPTER.validate_json(text)
    except ValidationError as exc:
        raise FrameError(_validation_message(exc)) from exc


def dump(frame: Frame) -> str:
    data = frame.model_dump(mode="json", exclude_none=True)
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _validation_message(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err["loc"])
        msg = str(err["msg"])
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "invalid frame: " + "; ".join(parts)
