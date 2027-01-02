"""``sevn serve``, ``sevn probe``, ``sevn doctor``, and ``sevn evals`` (D9, D13, D17)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn, cast

import typer

import sevn.runtime.installs
import sevn.secrets
import sevn.system
from sevn import __version__
from sevn.config import Settings
from sevn.domain.errors import DomainError
from sevn.domain.routines import RoutineService, TriggerKind
from sevn.errors import ConfigError
from sevn.evals.cli import evals_app
from sevn.http import AppState, create_app, web_dist_path
from sevn.paths import Paths
from sevn.probe import ProbeError, call_method, events_since, parse_params
from sevn.routines.webhooks import create_webhook
from sevn.secrets.backends import SecretBackend, backend_named, open_backend
from sevn.secrets.errors import SecretBackendReadOnly, SecretNotFound, SecretsBackendError
from sevn.service import ServiceError, ServiceManager, service_home, sevn_executable
from sevn.service import manager as service_manager
from sevn.store.db import upgrade
from sevn.voice.chains import model_root
from sevn.voice.provision import KOKORO, WHISPER, VoiceUnavailable, provision_assets

if TYPE_CHECKING:
    from sevn.identity.devices import DeviceRecord
    from sevn.identity.pairing import Ticket
    from sevn.protocol.errors import Scope

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
probe_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
contracts_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
secret_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
service_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
runtimes_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
computer_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)

traces_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
routine_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
voice_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
control_app = typer.Typer(no_args_is_help=True)
audit_app = typer.Typer(no_args_is_help=True)
app.add_typer(control_app, name="control")
app.add_typer(audit_app, name="audit")
app.add_typer(probe_app, name="probe")
app.add_typer(contracts_app, name="contracts")
app.add_typer(secret_app, name="secret")
app.add_typer(evals_app, name="evals")
app.add_typer(service_app, name="service", help="Run the host as a launchd or systemd service.")
app.add_typer(runtimes_app, name="runtimes", help="Install pinned copies of the CLI runtimes.")
app.add_typer(computer_app, name="computer", help="Install the driver for computer use.")

devices_app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
app.add_typer(devices_app, name="devices")
app.add_typer(traces_app, name="traces")
app.add_typer(routine_app, name="routine")
app.add_typer(voice_app, name="voice")


@voice_app.command("provision")
def voice_provision(engine: Annotated[str, typer.Argument(help="whisper or kokoro")]) -> None:
    """Download a voice model to the host cache and verify its pinned checksum."""
    bundles = {"whisper": ("whisper-small", WHISPER), "kokoro": ("kokoro", KOKORO)}
    if engine not in bundles:
        raise typer.BadParameter("engine must be whisper or kokoro")
    folder, assets = bundles[engine]
    try:
        asyncio.run(provision_assets(model_root() / folder, assets))
    except VoiceUnavailable as exc:
        typer.echo(f"voice unavailable: {exc.reason}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Provisioned {engine}")


@routine_app.command("create")
def routine_create(
    bot: Annotated[str, typer.Option(help="Bot id")],
    name: Annotated[str, typer.Option(help="Routine name")],
    text: Annotated[str, typer.Option(help="Instruction")],
    trigger_kind: Annotated[str, typer.Option(help="cron, interval, once, or webhook")] = "cron",
    schedule: Annotated[str, typer.Option(help="Cron expression or preset")] = "",
    timezone: Annotated[str, typer.Option(help="IANA timezone")] = "UTC",
    interval_s: Annotated[int | None, typer.Option(help="Interval in seconds")] = None,
    once_at: Annotated[datetime | None, typer.Option(help="Time for a one-off routine")] = None,
    show_secret: Annotated[
        bool, typer.Option(help="Reveal the webhook secret to redirected stdout")
    ] = False,
) -> None:
    """Create a host-local routine. A webhook key is generated and revealed once."""
    kinds: dict[str, TriggerKind] = {kind: kind for kind in ("cron", "interval", "once", "webhook")}
    kind = kinds.get(trigger_kind)
    if kind is None:
        raise typer.BadParameter("trigger kind must be cron, interval, once, or webhook")

    async def create() -> dict[str, object]:
        await upgrade(f"sqlite+aiosqlite:///{Paths.from_env().db}")
        if kind == "webhook":
            record, secret = await create_webhook(bot, name=name, text=text, timezone=timezone)
            result = record.model_dump(mode="json")
            if show_secret or sys.stdout.isatty():
                result["secret"] = secret
            return result
        record = await RoutineService().create(
            bot,
            name=name,
            text=text,
            schedule=schedule,
            timezone=timezone,
            trigger_kind=kind,
            interval_s=interval_s,
            once_at=once_at,
        )
        return record.model_dump(mode="json")

    try:
        result = asyncio.run(create())
    except (DomainError, SecretsBackendError) as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result))


_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_ANY_ADDRESS = frozenset({"0.0.0.0", "::", "[::]"})  # noqa: S104 — names, not a bind


@app.command()
def serve(
    home: Annotated[Path | None, typer.Option("--home")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    open_browser: Annotated[bool, typer.Option("--open")] = False,
    allow_remote_bind: Annotated[bool, typer.Option("--allow-remote-bind")] = False,
) -> None:
    """Serve the host on loopback unless ``--allow-remote-bind`` is set."""
    _apply_home(home)
    settings = _settings()
    bind_host = "127.0.0.1" if host is None else host
    bind_port = settings.http.port if port is None else port
    if bind_host not in _LOOPBACK and not allow_remote_bind:
        typer.echo(f"refusing to bind {bind_host}: pass --allow-remote-bind", err=True)
        raise typer.Exit(code=2)
    _require_secrets(settings)

    if bind_host in _ANY_ADDRESS and not settings.http.merged_allowed_hosts():
        # Plan 0055 D5: every interface, but no name the Host guard would accept.
        typer.echo(
            f"refusing to bind {bind_host} with no http.allowed_hosts: add the name clients "
            "use (config [http] allowed_hosts or SEVN_ALLOWED_HOSTS)",
            err=True,
        )
        raise typer.Exit(code=2)
    from sevn.log import setup

    paths = Paths.from_env()
    setup("INFO", paths.logs / "sevn.json")
    api = create_app(settings)
    state = _app_state(api)
    state.runtime.host = bind_host
    state.runtime.port = bind_port
    if open_browser and bind_host not in _LOOPBACK and bind_host not in _ANY_ADDRESS:
        # The login link works only on loopback; on a specific overlay address it would 403.
        typer.echo(
            f"not opening a browser: {bind_host} is not loopback, so the login link would be "
            "refused. Pair this browser instead: run `sevn pair --scope owner` on this machine "
            "and enter the code in the web app."
        )
        open_browser = False
    state.runtime.open_browser = open_browser
    import uvicorn

    uvicorn.run(
        api,
        host=bind_host,
        port=bind_port,
        log_level="info",
        log_config=None,
    )


@probe_app.command("call")
def probe_call(
    method: str,
    params: str,
    home: Annotated[Path | None, typer.Option("--home")] = None,
) -> None:
    """Call one method and print its result JSON."""
    _apply_home(home)
    _settings()
    try:
        body = parse_params(params)
        result = _run(call_method(method, body))
    except ProbeError as exc:
        _fail(exc)
    typer.echo(json.dumps(result))


@probe_app.command("events")
def probe_events(
    since: Annotated[int, typer.Option("--since")],
    home: Annotated[Path | None, typer.Option("--home")] = None,
) -> None:
    """Print durable events with ``seq`` greater than ``--since``."""
    _apply_home(home)
    _settings()
    try:
        result = _run(events_since(since))
    except ProbeError as exc:
        _fail(exc)
    typer.echo(json.dumps(result))


@contracts_app.command("export")
def contracts_export(
    root: Annotated[Path | None, typer.Option("--root")] = None,
) -> None:
    """Write ``protocol.schema.json`` and the TypeScript method table (D18)."""
    from sevn.contracts.export import export_contracts

    export_contracts(Path.cwd() if root is None else root)


@control_app.command("confirm")
def control_confirm(code: str, home: Annotated[Path | None, typer.Option("--home")] = None) -> None:
    """Authorize the pending host-permission change displayed on a paired device."""
    from sevn.domain.ids import new_id

    _apply_home(home)
    try:
        _run(call_method("control.confirm", {"code": code.strip().upper(), "op_id": new_id("op_")}))
    except ProbeError as exc:
        _fail(exc)
    typer.echo("Permission change confirmed. Retry the change on the paired device.")


@audit_app.command("export")
def audit_export(home: Annotated[Path | None, typer.Option("--home")] = None) -> None:
    """Write the local host's permission audit to stdout as JSON Lines."""
    from sevn.control.audit import page

    _apply_home(home)
    after = 0
    while True:
        result = _run(page(after, 200))
        for entry in result.rows:
            typer.echo(entry.model_dump_json())
            after = entry.id
        if len(result.rows) < 200:
            break


@app.command()
def doctor(
    as_json: Annotated[bool, typer.Option("--json")] = False,
    check: Annotated[bool, typer.Option("--check")] = False,
) -> None:
    """Print host paths, the secret backend, decision routing, Claude login, and host checks.

    ``--check`` also sends one test span to the observability exporter.
    """
    from sevn.observability.doctor import doctor_fields

    settings = _settings()
    paths = Paths.from_env()
    checks = sevn.system.run_checks(_host_checks(settings, paths), slow={"computer_use": 15.0})
    # In a thread like the checks above, so doctor also works where an event loop runs.
    with ThreadPoolExecutor(max_workers=1) as pool:
        claude_present, claude_login = pool.submit(lambda: _run(_claude_login())).result()
    decisions = settings.decisions
    payload: dict[str, object] = {
        "home": str(paths.home.resolve()),
        "db": str(paths.db),
        "secrets_backend": checks.pop("secrets_backend"),
        "web_dist": str(web_dist_path()),
        "version": __version__,
        "claude_present": claude_present,
        "claude_login": claude_login,
        "jev_key": _jev_key(settings, paths),
        "ollama": _ollama_reachable(),
        "allow_cli_fallback": decisions.allow_cli_fallback,
        "decisions_provider": decisions.provider,
    }
    payload.update(checks)
    if check:
        from sevn.runtime.procs import probe

        version = _run(probe("codex", "--version"))
        login = _run(probe("codex", "login", "status"))
        payload["codex_version"] = version[1] if version is not None and version[0] == 0 else None
        payload["codex_login"] = login[0] if login is not None else None
        opencode = _run(probe("opencode", "--version"))
        payload["opencode_version"] = (
            opencode[1] if opencode is not None and opencode[0] == 0 else None
        )

    from sevn.control.profile import effective
    from sevn.domain.errors import DomainError

    try:
        payload["host_control"] = effective().model_dump(mode="json")
    except DomainError as exc:
        payload["host_control"] = {"error": exc.message}
    payload.update(doctor_fields(settings, check=check))
    if as_json:
        typer.echo(json.dumps(payload))
        return
    for key, value in payload.items():
        typer.echo(f"{key}: {_doctor_text(value)}")


@secret_app.command("set")
def secret_set(name: str) -> None:
    """Store one secret. The value is read without echo and is never printed."""
    import getpass

    value = getpass.getpass("Secret: ")
    if value == "":
        typer.echo("secret value is empty", err=True)
        raise typer.Exit(code=1)
    settings = _settings()
    paths = Paths.from_env()
    chosen = sevn.secrets.selected_backend(settings, paths)
    try:
        backend_named(chosen, paths).set(name, value)
    except (SecretBackendReadOnly, SecretsBackendError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if settings.secrets.backend is None and chosen == "secret-service":
        _pin_secret_service(paths)
    typer.echo(f"stored {name}")


@secret_app.command("list")
def secret_list() -> None:
    """Print secret names. Values stay in the backend."""
    try:
        names = _open_secrets().names()
    except SecretsBackendError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    for name in names:
        typer.echo(name)


@secret_app.command("rm")
def secret_rm(name: str) -> None:
    """Delete one secret by name."""
    try:
        _open_secrets().delete(name)
    except (SecretNotFound, SecretBackendReadOnly, SecretsBackendError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"removed {name}")


@secret_app.command("migrate")
def secret_migrate(
    to: Annotated[str, typer.Option("--to", help="secret-service or age-file")],
) -> None:
    """Move every secret (and the host identity) to another backend, then switch to it.

    Each secret is read back from the target before ``secrets.backend`` is written to
    config.toml, and the source copies are deleted only after that.
    """
    from sevn.secrets.migrate import MigrationError, migrate

    settings = _settings()
    if os.environ.get("SEVN_SECRETS__BACKEND", "").strip():
        typer.echo(
            "SEVN_SECRETS__BACKEND is set and overrides config.toml; unset it after migrating",
            err=True,
        )
    try:
        outcome = migrate(settings, Paths.from_env(), to)
    except MigrationError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    count = len(outcome.names)
    noun = "secret" if count == 1 else "secrets"
    typer.echo(f"migrated {count} {noun} from {outcome.source} to {outcome.target}")
    if outcome.leftovers:
        typer.echo(
            f"could not delete the {outcome.source} copies of: {', '.join(outcome.leftovers)}",
            err=True,
        )
        raise typer.Exit(code=1)


@service_app.command("install")
def service_install(
    home: Annotated[Path | None, typer.Option("--home")] = None,
    port: Annotated[int | None, typer.Option("--port", min=1, max=65535)] = None,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Install and start the host as a launchd agent (macOS) or systemd user unit (Linux)."""
    manager = _service_manager()
    try:
        outcome = manager.install(sevn_executable(), service_home(home), port, force=force)
    except ServiceError as exc:
        _service_fail(exc)
    if outcome.action == "unchanged":
        typer.echo(f"{outcome.path} unchanged")
    else:
        verb = "replaced" if outcome.action == "replace" else "installed"
        typer.echo(f"{verb} {outcome.path}")
    for hint in outcome.hints:
        typer.echo(hint)


@service_app.command("uninstall")
def service_uninstall() -> None:
    """Stop the service and remove its unit or plist."""
    manager = _service_manager()
    try:
        outcome = manager.uninstall()
    except ServiceError as exc:
        _service_fail(exc)
    for warning in outcome.warnings:
        typer.echo(warning, err=True)
    typer.echo(f"removed {outcome.path}" if outcome.removed else "not-installed")


@service_app.command("status")
def service_status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Print running, stopped, failed or not-installed, with the last exit code."""
    manager = _service_manager()
    try:
        status = manager.status()
    except ServiceError as exc:
        _service_fail(exc)
    if as_json:
        typer.echo(json.dumps(status.to_json()))
        return
    if status.exit_code is None:
        typer.echo(status.state)
    else:
        typer.echo(f"{status.state} (exit code {status.exit_code})")


@service_app.command("logs")
def service_logs(follow: Annotated[bool, typer.Option("--follow", "-f")] = False) -> None:
    """Show the service log (journalctl on Linux, the launchd log file on macOS)."""
    manager = _service_manager()
    try:
        text = manager.logs(follow=follow)
    except ServiceError as exc:
        _service_fail(exc)
    if text:
        typer.echo(text, nl=not text.endswith("\n"))


@service_app.command("restart")
def service_restart() -> None:
    """Restart the service."""
    manager = _service_manager()
    try:
        manager.restart()
    except ServiceError as exc:
        _service_fail(exc)
    typer.echo("restarted")


@computer_app.command("install")
def computer_install() -> None:
    """Download, verify and install the pinned Cua Driver.

    Computer use stays off until ``[computer_use] enabled`` and the bot's switch are both on.
    """
    from sevn.computer.cua_install import install, load_pins
    from sevn.computer.errors import ComputerError

    try:
        typer.echo(f"installing Cua Driver {load_pins().version}…")
        path = _run(install())
    except ComputerError as exc:
        typer.echo(f"{exc.code}: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"installed Cua Driver in {path}")


@runtimes_app.command("install")
def runtimes_install(
    name: Annotated[str | None, typer.Argument()] = None,
    install_all: Annotated[bool, typer.Option("--all")] = False,
    version: Annotated[str | None, typer.Option("--version")] = None,
    sha256: Annotated[str | None, typer.Option("--sha256")] = None,
) -> None:
    """Download, verify and install a pinned CLI runtime, then make it current.

    A version outside the manifest needs ``--sha256``.
    """
    installs = sevn.runtime.installs
    if (name is None) == (not install_all):
        typer.echo("pass a runtime name or --all", err=True)
        raise typer.Exit(code=2)
    if install_all and (version is not None or sha256 is not None):
        typer.echo("--version and --sha256 need a runtime name, not --all", err=True)
        raise typer.Exit(code=2)
    try:
        names = list(installs.load_manifest().runtimes) if name is None else [name]
        for runtime in names:
            typer.echo(f"installing {runtime}…")
            path = installs.install(runtime, version=version, sha256=sha256)
            typer.echo(f"installed {runtime} {path.name} in {path}")
    except (installs.InstallError, ConfigError) as exc:
        _runtimes_fail(exc)


@runtimes_app.command("list")
def runtimes_list(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Show the managed versions, the system copy and which one the host uses."""
    installs = sevn.runtime.installs
    report: dict[str, dict[str, object]] = {}
    try:
        for runtime in installs.load_manifest().runtimes:
            found = installs.installed(runtime)
            system = shutil.which(runtime)
            used = installs.resolve(runtime)
            report[runtime] = {
                "managed": list(found.versions),
                "current": found.current,
                "system": system if system is not None and Path(system).is_absolute() else None,
                "used": "none" if used is None else used.source,
            }
    except (installs.InstallError, ConfigError) as exc:
        _runtimes_fail(exc)
    if as_json:
        typer.echo(json.dumps(report))
        return
    for runtime, entry in report.items():
        versions = cast("list[str]", entry["managed"])
        typer.echo(
            f"{runtime}: uses {entry['used']}; current {entry['current'] or '-'}; "
            f"managed {', '.join(versions) or '-'}; system {entry['system'] or '-'}"
        )


@runtimes_app.command("remove")
def runtimes_remove(
    name: str,
    version: Annotated[str | None, typer.Option("--version")] = None,
) -> None:
    """Remove a managed version, or every managed version of a runtime.

    Refused while a turn of that runtime is running and ``current`` would go.
    """
    installs = sevn.runtime.installs
    try:
        installs.remove(name, version=version)
    except (installs.InstallError, ConfigError) as exc:
        _runtimes_fail(exc)
    typer.echo(f"removed {name}" if version is None else f"removed {name} {version}")


def _runtimes_fail(exc: Exception) -> NoReturn:
    typer.echo(str(exc), err=True)
    raise typer.Exit(code=1) from exc


def _service_manager() -> ServiceManager:
    try:
        return service_manager()
    except ServiceError as exc:
        _service_fail(exc)


def _service_fail(exc: ServiceError) -> NoReturn:
    typer.echo(exc.message, err=True)
    raise typer.Exit(code=exc.exit_code) from exc


@traces_app.command("test")
def traces_test() -> None:
    """Send one ``sevn.test`` span with a redacted canary and print its trace id."""
    from sevn.observability.doctor import send_test_span

    sent = send_test_span(_settings())
    if not sent.ok:
        typer.echo(sent.problem, err=True)
        raise typer.Exit(code=1)
    typer.echo(sent.trace_id)


_PAIR_SCOPES: dict[str, Scope] = {"owner": "owner", "member": "member", "read_only": "read_only"}


@app.command()
def pair(
    scope: Annotated[str, typer.Option("--scope")] = "member",
    name: Annotated[str | None, typer.Option("--name")] = None,
    home: Annotated[Path | None, typer.Option("--home")] = None,
) -> None:
    """Print a one-time pairing code, URI and QR (plan 0055 D1). No host needs to run."""
    _apply_home(home)
    settings = _settings()
    chosen = _PAIR_SCOPES.get(scope)
    if chosen is None:
        typer.echo(f"unknown scope {scope}: use owner, member or read_only", err=True)
        raise typer.Exit(code=2)
    ticket = _run(_pair_ticket(settings, chosen, name))
    # The code comes first on direct hosts: it is what a browser user types. Public-mode
    # links are edge-only, where the short code is not accepted.
    if not settings.public_mode:
        typer.echo(f"Pairing code: {ticket.short_code}")
    typer.echo(f"Scope: {chosen}, expires {ticket.expires_at:%H:%M:%S} UTC")
    typer.echo(ticket.qr_uri)
    typer.echo(_qr_text(ticket.qr_uri))


@devices_app.command("list")
def devices_list(
    as_json: Annotated[bool, typer.Option("--json")] = False,
    home: Annotated[Path | None, typer.Option("--home")] = None,
) -> None:
    """List paired devices from the store. No host needs to run."""
    _apply_home(home)
    _settings()
    rows = _run(_devices_list())
    if as_json:
        typer.echo(json.dumps([row.model_dump(mode="json") for row in rows]))
        return
    for row in rows:
        state = "revoked" if row.revoked_at is not None else "active"
        typer.echo(f"{row.id}  {row.scope:<9}  {state:<7}  {row.name} ({row.platform})")


@devices_app.command("revoke")
def devices_revoke(
    device_id: str,
    home: Annotated[Path | None, typer.Option("--home")] = None,
) -> None:
    """Revoke a device. A running host revokes it and closes its live sessions at once."""
    from sevn.identity.devices import DeviceError

    _apply_home(home)
    _settings()
    try:
        record = _run(_devices_revoke(device_id))
    except DeviceError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"revoked {record.id}")


async def _store_ready() -> None:
    from sevn.store.db import upgrade

    await upgrade(f"sqlite+aiosqlite:///{Paths.from_env().db}")


async def _pair_ticket(settings: Settings, scope: Scope, name: str | None) -> Ticket:
    from sevn.identity import load_or_create
    from sevn.identity.pairing import start

    await _store_ready()
    identity = load_or_create(open_backend(settings, Paths.from_env()))
    return await start(
        identity=identity,
        http=settings.http,
        scope=scope,
        name=name,
        edge_url=settings.edge.url,
        public_mode=settings.public_mode,
    )


async def _devices_list() -> list[DeviceRecord]:
    from sevn.identity.devices import list_devices

    await _store_ready()
    return await list_devices()


async def _devices_revoke(device_id: str) -> DeviceRecord:
    from sevn.identity.devices import revoke

    live = await _devices_revoke_live(device_id)
    if live is not None:
        return live
    await _store_ready()
    # The host's own CLI is local, so it may revoke the last owner device.
    return await revoke(device_id, allow_last_owner=True)


async def _devices_revoke_live(device_id: str) -> DeviceRecord | None:
    """Revoke through a running host's hub, which closes the device's live sessions (D2).

    ``None`` when no host answers for this home; the caller then writes offline.
    """
    import secrets

    from sevn import control
    from sevn.identity.devices import DeviceError, DeviceRecord
    from sevn.probe import HostRefused, HostUnreachable

    run = Paths.from_env().run
    if not (run / "token").is_file():
        return None
    if not (run / "bind").is_file() and control.client_path(run) is None:
        return None
    try:
        result = await call_method(
            "devices.revoke", {"id": device_id, "op_id": "op_cli_" + secrets.token_hex(8)}
        )
    except HostRefused as exc:
        # The host answered: its refusal stands, and nothing is written offline.
        if exc.code == "not_found":
            raise DeviceError("not_found", str(exc)) from exc
        if exc.code == "last_owner":
            raise DeviceError("last_owner", str(exc)) from exc
        raise DeviceError("internal", str(exc)) from exc
    except HostUnreachable:
        return None
    except ProbeError as exc:
        # A host answered but the call did not go through: never claim success, and never
        # write offline behind a running host's back.
        raise DeviceError("internal", f"the running host did not revoke the device: {exc}") from exc
    return DeviceRecord.model_validate(result)


def _qr_text(data: str) -> str:
    import io

    import segno

    out = io.StringIO()
    segno.make(data, error="m").terminal(out=out, compact=True)
    return out.getvalue()


def _open_secrets() -> SecretBackend:
    return open_backend(_settings(), Paths.from_env())


def _pin_secret_service(paths: Paths) -> None:
    """Pin ``secret-service`` in config.toml once secrets live there (D4).

    Without the pin, a later start with a locked keyring would select the age file and
    silently start on a fresh one (and a new host identity) instead of refusing.
    """
    try:
        path = sevn.secrets.pin_backend(paths, "secret-service")
    except (ConfigError, OSError) as exc:
        typer.echo(f"could not pin the secret backend: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f'pinned [secrets] backend = "secret-service" in {path}', err=True)


def _require_secrets(settings: Settings) -> None:
    """Refuse to start on a configured Secret Service that is locked or missing (D4).

    When no backend is configured and the selection picks the Secret Service, pin that
    choice in config.toml (see :func:`_pin_secret_service`).
    """
    paths = Paths.from_env()
    configured = settings.secrets.backend
    if configured is None:
        if sevn.secrets.selected_backend(settings, paths) == "secret-service":
            _pin_secret_service(paths)
        return
    if configured != "secret-service":
        return
    state = sevn.secrets.probe_secret_service()
    if state == "unlocked":
        return
    if state == "locked":
        message = (
            "secrets_locked: the Secret Service collection is locked; "
            "unlock it (log in to the desktop session) and start again"
        )
    else:
        message = (
            "secrets_unavailable: secrets.backend is secret-service but no Secret Service "
            "answered on the session bus; sevn will not fall back to another backend"
        )
    typer.echo(message, err=True)
    raise typer.Exit(code=1)


def _host_checks(settings: Settings, paths: Paths) -> dict[str, Callable[[], object]]:
    """The doctor checks that run concurrently, each bounded at 2 s (plan 0025 D7)."""
    system = sevn.system
    checks: dict[str, Callable[[], object]] = {
        "secrets_backend": lambda: _secrets_backend(settings, paths),
        "platform": lambda: system.probe_platform(),
        "service": lambda: system.probe_service(),
        "runtimes": _runtimes_report,
        "browser": lambda: _browser_report(settings),
        "computer_use": lambda: _computer_report(settings),
    }
    if sys.platform.startswith("linux"):
        checks["bubblewrap"] = lambda: system.probe_bubblewrap(in_container=system.in_container())
        checks["display"] = lambda: system.probe_display()
        checks["portals"] = lambda: system.probe_portals()
        checks["linger"] = lambda: system.probe_linger()
    else:
        for key in ("bubblewrap", "display", "portals", "linger"):
            checks[key] = lambda: system.NOT_APPLICABLE
    ordered = ("secrets_backend", "platform", "service", "bubblewrap", "display", "portals")
    keys = (*ordered, "linger", "runtimes", "browser", "computer_use")
    return {key: checks[key] for key in keys}


def _runtimes_report() -> dict[str, dict[str, str | None]]:
    report: dict[str, dict[str, str | None]] = {}
    for name in sevn.runtime.installs.RUNTIMES:
        found = sevn.runtime.installs.resolve(name)
        if found is None:
            report[name] = {"source": "none", "version": None}
        else:
            report[name] = {"source": found.source, "version": found.version}
    return report


async def _chrome_version(chrome: Path) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            str(chrome),
            "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        async with asyncio.timeout(1.5):
            out, _ = await process.communicate()
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
        return None
    if process.returncode != 0:
        return None
    version = out.decode("utf-8", errors="replace").strip()
    return version[:120] if version else None


def _browser_report(settings: Settings) -> dict[str, object]:
    """The Chrome the browser engine would launch, its version, and headless or not (D2, D12)."""
    from sevn.browser.chrome import resolve_chrome_executable, resolve_headless

    chrome = resolve_chrome_executable(settings)
    headless = resolve_headless(
        settings.browser.headless, platform=sys.platform, environ=os.environ
    )
    report: dict[str, object] = {"chrome": None, "version": None, "headless": headless}
    if chrome is None:
        return report
    report["chrome"] = str(chrome)
    version = _run(_chrome_version(chrome))
    if version is not None:
        report["version"] = version
    return report


def _computer_report(settings: Settings) -> dict[str, object]:
    """Computer use: both the sevn view and the driver's own doctor (plan 0060 D9)."""
    from sevn.computer import caps
    from sevn.computer.cua_daemon import examine
    from sevn.computer.cua_install import missing_message, resolve_driver

    report: dict[str, object] = {"enabled": settings.computer_use.enabled, "status": "off"}
    if caps.host_wayland_partial():
        report["wayland"] = "partial"
    if not settings.computer_use.enabled:
        return report
    driver = resolve_driver(settings)
    if driver is None:
        return {**report, "status": "not_installed", "message": missing_message(settings)}
    found = _run(examine(driver.path))
    return {
        **report,
        "status": found.status,
        "message": found.message,
        "source": driver.source,
        "version": found.version,
        "doctor": found.raw,
    }


def _doctor_text(value: object) -> str:
    if not isinstance(value, dict):
        return str(value)
    parts: list[str] = []
    for name, entry in cast("dict[str, object]", value).items():
        if isinstance(entry, dict):
            fields = cast("dict[str, object]", entry)
            words = [str(fields.get("source", "")), str(fields.get("version") or "")]
            parts.append(f"{name}={' '.join(word for word in words if word)}")
        else:
            parts.append(f"{name}={entry}")
    return ", ".join(parts)


def _apply_home(home: Path | None) -> None:
    if home is not None:
        os.environ["SEVN_HOME"] = str(home)


def _settings() -> Settings:
    try:
        return Settings.load()
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


async def _claude_login() -> tuple[bool, int | None]:
    """Whether ``claude`` is on PATH, and the ``claude auth status`` exit code.

    The status text is discarded. A missing binary or a timed-out process
    reports no exit code.
    """
    binary = shutil.which("claude")
    if binary is None or not Path(binary).is_absolute():
        return False, None
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "auth",
            "status",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return True, None
    try:
        code = await asyncio.wait_for(process.wait(), timeout=15)
    except TimeoutError:
        process.kill()
        await process.wait()
        return True, None
    return True, code


def _jev_key(settings: Settings, paths: Paths) -> str:
    """``yes`` when a TypeSafe key is configured. The value is not printed."""
    if os.environ.get("TYPESAFE_API_KEY", "").strip() != "":
        return "yes"
    try:
        open_backend(settings, paths).get("provider/typesafe")
    except SecretNotFound:
        return "no"
    except SecretsBackendError:
        return "unknown"
    return "yes"


def _ollama_reachable() -> str:
    """``yes`` when ``SEVN_OLLAMA_URL`` answers. A missing or dead URL is ``no``."""
    url = os.environ.get("SEVN_OLLAMA_URL", "").strip()
    if url == "":
        return "no"
    import httpx

    try:
        response = httpx.get(url, timeout=2.0)
    except (httpx.HTTPError, OSError):
        return "no"
    if response.status_code >= 400:
        return "no"
    return "yes"


def _secrets_backend(settings: Settings, paths: Paths) -> str:
    """The selected backend; a configured Secret Service that is not unlocked says so."""
    choice = sevn.secrets.selected_backend(settings, paths)
    if settings.secrets.backend == "secret-service":
        state = sevn.secrets.probe_secret_service()
        if state != "unlocked":
            return f"{choice} ({state})"
    return choice


def _run[T](main: Coroutine[object, object, T]) -> T:
    return asyncio.run(main)


def _fail(exc: ProbeError) -> NoReturn:
    typer.echo(str(exc), err=True)
    raise typer.Exit(code=1)


def _app_state(api: object) -> AppState:
    state = getattr(getattr(api, "state", None), "sevn", None)
    if not isinstance(state, AppState):
        raise RuntimeError("sevn app state is missing")
    return state
