"""Host permission and audit protocol types."""

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sevn.config import HostControlSettings, HostLevel, Permission
from sevn.contracts.errors import JsonObject

type Source = Literal["default", "config", "control.toml"]


class EffectiveProfile(BaseModel):
    level: HostLevel
    packages: Permission
    services: Permission
    sudo: Permission
    docker_socket: bool = False
    fs_extra_roots: list[Path] = Field(default_factory=list[Path])


class ProfileResult(BaseModel):
    profile: EffectiveProfile
    sources: dict[str, Source]


class ControlSetParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patch: HostControlSettings
    op_id: str | None = None
    confirmation: str | None = Field(default=None, max_length=32)


class AuditListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    after: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=200)


class AuditEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    at: datetime
    actor: Literal["owner", "bot", "host"]
    session_id: str | None
    device_id: str | None
    bot_id: str | None
    action: str
    outcome: str
    detail: JsonObject


class AuditPage(BaseModel):
    rows: list[AuditEntry]


class ControlConfirmParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[0-9A-F]{12}$")
    op_id: str | None = None


class ControlConfirmResult(BaseModel):
    confirmed: bool


type FsGrantMode = Literal["ro", "rw"]


class FsGrant(BaseModel):
    path: Path
    mode: FsGrantMode


class FsGrantListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_id: str


class FsGrantParams(FsGrantListParams):
    path: Path
    mode: FsGrantMode
    op_id: str | None = None


class FsRevokeParams(FsGrantListParams):
    path: Path
    op_id: str | None = None


class FsGrantList(BaseModel):
    grants: list[FsGrant]


class FsRevokeResult(BaseModel):
    path: Path
