"""MCP registry and sign-in wire contracts."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type Transport = Literal["stdio", "http"]
type Auth = Literal["none", "secret_refs", "oauth"]


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    transport: Transport
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env_refs: dict[str, str] = Field(default_factory=dict)
    header_refs: dict[str, str] = Field(default_factory=dict)
    auth: Auth = "none"
    enabled: bool = True


class ServerRecord(ServerConfig):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: str
    created_at: datetime
    allowed: bool = False
    signed_in: bool = False


class McpListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str | None = None


class McpListResult(BaseModel):
    servers: list[ServerRecord]


class McpAddParams(ServerConfig):
    op_id: str | None = None


class McpServerParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: str


class McpMutationParams(McpServerParams):
    op_id: str | None = None


class McpUpdateParams(McpMutationParams):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    transport: Transport | None = None
    command: str | None = None
    args: list[str] | None = None
    url: str | None = None
    env_refs: dict[str, str] | None = None
    header_refs: dict[str, str] | None = None
    auth: Auth | None = None
    enabled: bool | None = None


class McpAllowParams(McpMutationParams):
    bot_id: str


class McpTestTool(BaseModel):
    name: str
    description: str | None = None


class McpTestResult(BaseModel):
    tools: list[McpTestTool]


class OAuthStartParams(McpMutationParams):
    redirect_uri: str | None = Field(default=None, max_length=2048)
    grant: Literal["authorization_code", "device_code"] = "authorization_code"


class OAuthStartResult(BaseModel):
    state: str | None = None
    authorization_url: str | None = None
    user_code: str | None = None
    verification_uri: str | None = None


class OAuthCompleteParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str = Field(min_length=1, max_length=1024)
    code: str = Field(min_length=1, max_length=4096)
    op_id: str | None = None


class McpDone(BaseModel):
    ok: bool = True


class McpSecretRefsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class McpSecretRef(BaseModel):
    name: str
    exists: bool = True


class McpSecretRefsResult(BaseModel):
    secrets: list[McpSecretRef]
