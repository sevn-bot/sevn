"""Host settings from SEVN_* variables and $SEVN_HOME/config.toml."""

from __future__ import annotations

import os
import re
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from sevn.errors import ConfigError
from sevn.paths import Paths

type BackendName = Literal["keychain", "age-file", "env", "secret-service"]
type DecisionProvider = Literal["jev", "llm", "rules"]
type ExporterName = Literal["none", "logfire", "otlp"]
type ExportPreset = Literal["", "datadog-agent", "datadog-agentless"]
type OtlpProtocol = Literal["http/protobuf", "grpc"]

SECRET_REF_PREFIX = "secret://"  # noqa: S105 — the reference scheme, not a value


class ProtocolSettings(BaseModel):
    session_queue_limit: int = 1000


class LinkSettings(BaseModel):
    """The local WebRTC sidecar (plan 0065 D3, D5)."""

    enabled: bool | None = None
    local_ice: Literal["host"] = "host"
    binary: Path | None = None
    term_timeout: float = Field(default=5.0, gt=0)


class EdgeSettings(BaseModel):
    """Optional edge base URL (plan 0080 D2/D4): ``https://edge.example`` or ``http://...``."""

    url: str | None = None

    @field_validator("url")
    @classmethod
    def _edge_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            return None
        if not cleaned.startswith(("https://", "http://")):
            raise ValueError("edge.url must be an http:// or https:// URL")
        return cleaned


class SecretsSettings(BaseModel):
    backend: BackendName | None = None


class HttpSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    # Plan 0055 D5: extra Host names (``host`` or ``host:port``), e.g. a tailnet name.
    allowed_hosts: list[str] = Field(default_factory=list)
    # ``https`` when a proxy such as ``tailscale serve`` terminates TLS in front of sevn.
    public_scheme: Literal["http", "https"] = "http"
    # Exact origins of web clients served by other hosts (``https://linux.tailnet.ts.net``).
    allowed_origins: list[str] = Field(default_factory=list)
    # Extra CSP ``connect-src`` sources: other hosts this SPA dials (plan 0055 D8).
    connect_src: list[str] = Field(default_factory=list)

    def merged_allowed_hosts(self) -> list[str]:
        """``allowed_hosts`` then ``SEVN_ALLOWED_HOSTS`` (comma-separated), lower-cased, deduped.

        The one list the Host guard, the WebSocket session and the pairing URL share.
        """
        raw = [*self.allowed_hosts, *os.environ.get("SEVN_ALLOWED_HOSTS", "").split(",")]
        merged: list[str] = []
        for item in raw:
            cleaned = item.strip().lower()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
        return merged


def _short_duration(value: object) -> object:
    """``10m`` and the like as a ``timedelta``; anything else goes to Pydantic unchanged."""
    if isinstance(value, str) and (matched := re.fullmatch(r"([0-9]+)([smhd])", value)):
        scale = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        return timedelta(seconds=int(matched[1]) * scale[matched[2]])
    return value


class RuntimeSettings(BaseModel):
    """Host-wide runtime caps (D7). Absent config keeps the defaults."""

    max_running_turns: int = 3
    failover_cooldown: timedelta = timedelta(hours=1)

    @field_validator("failover_cooldown", mode="before")
    @classmethod
    def _parse_cooldown(cls, value: object) -> object:
        return _short_duration(value)


class BrowserSettings(BaseModel):
    """The bots' Chrome (plan 0060 D2). ``headless = None`` picks per display."""

    chrome_path: Path | None = None
    headless: bool | None = None
    transport: Literal["pipe", "port"] = "pipe"


class ComputerUseSettings(BaseModel):
    """The host switch for computer use (plan 0060 D10). A bot also needs its own."""

    enabled: bool = False


class ComputerSettings(BaseModel):
    """Cua Driver (plan 0060 D8, D9). ``cua_path`` runs the owner's copy, not the managed one."""

    cua_path: Path | None = None
    idle_stop: timedelta = Field(default=timedelta(minutes=10), gt=timedelta(0))

    @field_validator("idle_stop", mode="before")
    @classmethod
    def _parse_idle_stop(cls, value: object) -> object:
        return _short_duration(value)


class ScreenSettings(BaseModel):
    """Screen capture settings (plan 0075 D6). Default: on when the host may capture."""

    enabled: bool | None = None
    test_pattern: bool = False


class VoiceSettings(BaseModel):
    enabled: bool = False


class BotsSettings(BaseModel):
    """Per-bot limits from spec §5.1. Absent config keeps the defaults."""

    max_parallel_agents: int = 3
    max_count: int = Field(default=50, gt=0)
    max_creation_depth: int = Field(default=2, ge=0)
    creations_per_hour: int = Field(default=5, gt=0)
    fanout_timeout_seconds: int = Field(default=1800, gt=0)


class BudgetsSettings(BaseModel):
    """Daily spend caps in USD for routines. Unset means no cap."""

    daily_usd_per_bot: float | None = None
    daily_usd_host: float | None = None


class DecisionThresholds(BaseModel):
    """Confidence gates for the jev router questions (D4)."""

    intent: float = 0.70
    target: float = 0.65
    busy: float = 0.60
    delivery: float | None = None
    context: float | None = None


class MemorySettings(BaseModel):
    """Pinned memories share one byte budget (D9). Absent config keeps 4 KB.

    Recall memories are chosen per turn from the message. Sizes are UTF-8 bytes of memory text.
    """

    pinned_budget: int = 4096
    recall_mode: Literal["retrieved", "all"] = "retrieved"
    """``all`` puts every recall memory in the prompt, whatever the message is about."""
    recall_whole_budget: int = Field(default=4096, ge=0)
    """A bot whose recall memories total at most this many bytes gets all of them."""
    recall_top_k: int = Field(default=5, ge=0)
    """The most recall memories one turn adds."""
    recall_turn_budget: int = Field(default=1024, ge=0)
    """The most bytes one turn adds. A memory that does not fit is left out whole."""
    recall_min_terms: int = Field(default=2, ge=1)
    """Words a memory must share with the message, or all of them in a shorter message."""
    recall_fallback_k: int = Field(default=3, ge=0)
    """How many of the newest recall memories a message without usable words adds."""
    history_recall: bool = True
    """Add excerpts of matching older messages once a lane's older turns left the window."""
    history_recall_scope: Literal["thread", "bot"] = "thread"
    """``bot`` also takes them from the bot's other lanes."""
    history_recall_top_k: int = Field(default=4, ge=0, le=20)
    """The most excerpts one turn adds."""
    history_recall_budget: int = Field(default=2048, ge=0)
    """The most bytes one turn's excerpt lines take. One that does not fit is left out."""


class DecisionsSettings(BaseModel):
    """How the host answers decision points (spec §7, D4)."""

    provider: DecisionProvider = "jev"
    jev_model: str = "jev-1.13.0"
    llm_model: str = ""
    ollama_model: str = "llama3.2:3b"
    allow_cli_fallback: bool = True
    evals_on: bool = False
    thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)


class EvalsSettings(BaseModel):
    """Online scoring knobs (plan 0095 D2, D4). The switch stays ``decisions.evals_on``."""

    sample_ratio: float = Field(default=0.05, ge=0.0, le=1.0)
    judge_model: str = ""
    """``LLMJudge`` model when a dataset names none. Empty: the cheapest configured model."""
    max_online_per_hour: int = Field(default=20, ge=0)
    budget_usd_per_day: float = Field(default=1.00, ge=0.0)


class RuntimeInstallSettings(BaseModel):
    """One CLI runtime's resolution policy (plan 0025 D6)."""

    use_system: bool = True
    env: dict[str, str] = Field(default_factory=dict)


class CodexRuntimeSettings(RuntimeInstallSettings):
    processes: Literal[1] = 1


class AcpAgentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env_refs: dict[str, str] = Field(default_factory=dict)

    @field_validator("env_refs")
    @classmethod
    def _secret_references(cls, refs: dict[str, str]) -> dict[str, str]:
        if any(not value.startswith("secret://") or len(value) == 9 for value in refs.values()):
            raise ValueError("ACP environment values require secret references")
        return refs


class AcpSettings(BaseModel):
    agents: dict[str, AcpAgentSettings] = Field(default_factory=dict)


class RuntimesSettings(BaseModel):
    """Managed CLI runtime installs (plan 0025 D6).

    ``dir`` overrides ``$SEVN_HOME/runtimes`` (``SEVN_RUNTIMES_DIR`` overrides both). Each
    runtime's ``use_system`` lets resolution fall back to the copy on ``PATH``.
    """

    model_config = ConfigDict(populate_by_name=True)

    dir: Path | None = None
    claude: RuntimeInstallSettings = Field(default_factory=RuntimeInstallSettings)
    opencode: RuntimeInstallSettings = Field(default_factory=RuntimeInstallSettings)
    codex: CodexRuntimeSettings = Field(default_factory=CodexRuntimeSettings)
    acp: AcpSettings = Field(default_factory=AcpSettings)
    cursor_agent: RuntimeInstallSettings = Field(
        default_factory=RuntimeInstallSettings, alias="cursor-agent"
    )

    def for_runtime(self, name: str) -> RuntimeInstallSettings:
        """The policy for ``name``; a runtime without a section keeps the defaults."""
        match name:
            case "claude":
                return self.claude
            case "opencode":
                return self.opencode
            case "codex":
                return self.codex
            case "cursor-agent":
                return self.cursor_agent
            case _:
                return RuntimeInstallSettings()


class ObservabilitySettings(BaseModel):
    """OTel export (spec §12, plan 0015 D1). Nothing is exported unless an exporter is on.

    ``exporter = None`` means auto: Logfire when the secret ``logfire/token`` exists,
    else off. ``headers`` values are ``secret://<name>`` references, resolved only
    when the exporters are built.
    """

    exporter: ExporterName | None = None
    preset: ExportPreset = ""
    endpoint: str = ""
    headers: dict[str, str] = Field(default_factory=dict[str, str])
    protocol: OtlpProtocol = "http/protobuf"
    capture_content: bool = False
    sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    datadog_site: str = "datadoghq.com"
    service_name: str = "sevnd"

    @field_validator("headers")
    @classmethod
    def _headers_are_secret_refs(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            # Name the header only: the refused value may be a credential.
            if not item.startswith(SECRET_REF_PREFIX) or item == SECRET_REF_PREFIX:
                raise ValueError(
                    f"header {key!r} must be a {SECRET_REF_PREFIX}<name> reference; "
                    "store the value with the secret backend"
                )
        return value

    @model_validator(mode="after")
    def _agentless_is_http(self) -> ObservabilitySettings:
        if self.preset == "datadog-agentless" and self.protocol == "grpc":
            raise ValueError(
                "preset 'datadog-agentless' does not support protocol 'grpc'; "
                "Datadog's agentless intake accepts http/protobuf only"
            )
        return self


type HostLevel = Literal["restricted", "standard", "full"]
type Permission = Literal["never", "ask", "allow"]


class HostControlSettings(BaseModel):
    """Owner-supplied values. Omitted fields inherit the selected level's defaults."""

    model_config = ConfigDict(extra="forbid")

    level: HostLevel | None = None
    fs_extra_roots: list[Path] = Field(default_factory=list[Path])
    packages: Permission | None = None
    services: Permission | None = None
    docker_socket: bool = False
    sudo: Permission | None = None


class HostSettings(BaseModel):
    control: HostControlSettings = Field(default_factory=HostControlSettings)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SEVN_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    host: HostSettings = Field(default_factory=HostSettings)
    protocol: ProtocolSettings = Field(default_factory=ProtocolSettings)
    link: LinkSettings = Field(default_factory=LinkSettings)
    secrets: SecretsSettings = Field(default_factory=SecretsSettings)
    edge: EdgeSettings = Field(default_factory=EdgeSettings)
    http: HttpSettings = Field(default_factory=HttpSettings)
    # Plan 0080 D9: fly.io/public hosts serve only /health and /hooks/* (no SPA, no /ws).
    public_mode: bool = False
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    bots: BotsSettings = Field(default_factory=BotsSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    browser: BrowserSettings = Field(default_factory=BrowserSettings)
    computer_use: ComputerUseSettings = Field(default_factory=ComputerUseSettings)
    screen: ScreenSettings = Field(default_factory=ScreenSettings)
    computer: ComputerSettings = Field(default_factory=ComputerSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)
    decisions: DecisionsSettings = Field(default_factory=DecisionsSettings)
    evals: EvalsSettings = Field(default_factory=EvalsSettings)
    budgets: BudgetsSettings = Field(default_factory=BudgetsSettings)
    runtimes: RuntimesSettings = Field(default_factory=RuntimesSettings)

    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml_file = Paths.from_env().home / "config.toml"
        return (
            init_settings,
            env_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=toml_file),
        )

    @model_validator(mode="after")
    def _public_mode_needs_edge(self) -> Self:
        if self.public_mode and self.edge.url is None:
            raise ValueError("public_mode requires edge.url (set SEVN_EDGE__URL or [edge] url)")
        return self

    @classmethod
    def load(cls) -> Settings:
        try:
            return cls()
        except ValidationError as exc:
            raise ConfigError(_validation_message(exc)) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"config.toml: {exc}") from exc


def _validation_message(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err["loc"])
        parts.append(f"{loc}: {err['msg']}")
    return "invalid config: " + "; ".join(parts)
