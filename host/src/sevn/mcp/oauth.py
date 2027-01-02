"""Host-side OAuth state, PKCE, and token references for configured MCP servers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from dataclasses import dataclass
from time import monotonic, time
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.mcp import OAuthStartResult, ServerRecord
from sevn.domain.session import open_session
from sevn.mcp import registry
from sevn.mcp.registry import resolve_refs, valid_endpoint
from sevn.paths import Paths
from sevn.secrets.backends import open_backend
from sevn.secrets.registry import register
from sevn.store.models import McpServer

_STATE_TTL = 600
_MAX_STATES = 128
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class _Metadata(BaseModel):
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    device_authorization_endpoint: str | None = None
    code_challenge_methods_supported: list[str] | None = None


class _Tokens(BaseModel):
    access_token: str
    refresh_token: str | None = None
    expires_in: int = 3600


class _Device(BaseModel):
    device_code: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int = 5


class _SavedGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    refresh_token: str | None = None
    client_id: str
    token_endpoint: str
    expires_at: float


@dataclass(frozen=True)
class _Authorization:
    server: ServerRecord
    token_endpoint: str
    client_id: str
    verifier: str
    redirect_uri: str
    loopback: bool
    device_id: str | None
    expires_at: float


_states: dict[str, _Authorization] = {}
_device_tasks: set[asyncio.Task[None]] = set()
_refresh_locks: dict[str, asyncio.Lock] = {}


def _failed() -> ProtocolError:
    return ProtocolError("oauth_failed", "MCP OAuth provider request failed")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


async def _discover(client: httpx.AsyncClient, resource: str) -> _Metadata:
    suffix = urlsplit(resource).path.rstrip("/")
    response = await client.get(f"{_origin(resource)}/.well-known/oauth-protected-resource{suffix}")
    if response.status_code == 404 and suffix:
        response = await client.get(f"{_origin(resource)}/.well-known/oauth-protected-resource")
    response.raise_for_status()
    protected = response.json()
    issuer = protected["authorization_servers"][0]
    if not isinstance(issuer, str):
        raise _failed()
    valid_endpoint(issuer)
    issuer_path = urlsplit(issuer).path.rstrip("/")
    response = await client.get(
        f"{_origin(issuer)}/.well-known/oauth-authorization-server{issuer_path}"
    )
    response.raise_for_status()
    metadata = _Metadata.model_validate(response.json())
    if metadata.issuer.rstrip("/") != issuer.rstrip("/"):
        raise _failed()
    for endpoint in (
        metadata.authorization_endpoint,
        metadata.token_endpoint,
        metadata.registration_endpoint,
        metadata.device_authorization_endpoint,
    ):
        if endpoint is not None:
            valid_endpoint(endpoint)
    if metadata.code_challenge_methods_supported is not None and (
        "S256" not in metadata.code_challenge_methods_supported
    ):
        raise _failed()
    return metadata


async def _client_id(
    client: httpx.AsyncClient, metadata: _Metadata, redirect_uri: str, grant: str
) -> str:
    if metadata.registration_endpoint is None:
        raise ProtocolError("oauth_failed", "MCP provider does not offer client registration")
    response = await client.post(
        metadata.registration_endpoint,
        json={
            "client_name": "sevn",
            "redirect_uris": [redirect_uri],
            "grant_types": [grant, "refresh_token"],
            "token_endpoint_auth_method": "none",
        },
    )
    response.raise_for_status()
    client_id = response.json()["client_id"]
    if not isinstance(client_id, str) or not client_id:
        raise _failed()
    return client_id


async def start(
    server_id: str,
    *,
    redirect_uri: str,
    loopback: bool,
    device_id: str | None,
    grant: str = "authorization_code",
) -> OAuthStartResult:
    server = await registry.McpRegistry().get(server_id)
    if not server.enabled or server.auth != "oauth" or server.url is None:
        raise ProtocolError("invalid_params", "MCP server is not configured for OAuth")
    try:
        async with registry.oauth_http_client() as client:
            metadata = await _discover(client, server.url)
            client_id = await _client_id(
                client, metadata, redirect_uri, _DEVICE_GRANT if grant == "device_code" else grant
            )
            if grant == "device_code":
                return await _start_device(client, server, metadata, client_id)
    except (httpx.HTTPError, ValidationError, KeyError, ValueError, TypeError, IndexError):
        raise _failed() from None

    for expired in [key for key, state in _states.items() if state.expires_at <= monotonic()]:
        del _states[expired]
    if len(_states) >= _MAX_STATES:
        raise ProtocolError("rate_limited", "Too many pending MCP OAuth sign-ins")
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    _states[state] = _Authorization(
        server,
        metadata.token_endpoint,
        client_id,
        verifier,
        redirect_uri,
        loopback,
        device_id,
        monotonic() + _STATE_TTL,
    )
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": server.url,
        }
    )
    endpoint = metadata.authorization_endpoint
    return OAuthStartResult(
        state=state, authorization_url=f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"
    )


async def complete(state: str, code: str, *, loopback: bool, device_id: str | None) -> None:
    authorization = _states.get(state)
    if (
        authorization is None
        or authorization.expires_at <= monotonic()
        or authorization.loopback != loopback
        or authorization.device_id != device_id
    ):
        raise ProtocolError("invalid_oauth_state", "MCP authorization state is unknown or expired")
    del _states[state]
    tokens = await _exchange(
        authorization.token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": authorization.client_id,
            "redirect_uri": authorization.redirect_uri,
            "code_verifier": authorization.verifier,
            "resource": authorization.server.url or "",
        },
    )
    await _save(authorization.server, authorization.client_id, authorization.token_endpoint, tokens)


async def _exchange(endpoint: str, data: dict[str, str]) -> _Tokens:
    valid_endpoint(endpoint)
    try:
        async with registry.oauth_http_client() as client:
            response = await client.post(endpoint, data=data)
            response.raise_for_status()
            return _Tokens.model_validate(response.json())
    except (httpx.HTTPError, ValidationError, ValueError):
        raise _failed() from None


async def _start_device(
    client: httpx.AsyncClient, server: ServerRecord, metadata: _Metadata, client_id: str
) -> OAuthStartResult:
    endpoint = metadata.device_authorization_endpoint
    if endpoint is None:
        raise ProtocolError("oauth_failed", "MCP provider does not offer device sign-in")
    if len(_device_tasks) >= _MAX_STATES:
        raise ProtocolError("rate_limited", "Too many pending MCP OAuth sign-ins")
    response = await client.post(endpoint, data={"client_id": client_id})
    response.raise_for_status()
    device = _Device.model_validate(response.json())
    valid_endpoint(device.verification_uri)
    task = asyncio.create_task(_poll_device(server, metadata.token_endpoint, client_id, device))
    _device_tasks.add(task)
    task.add_done_callback(_device_tasks.discard)
    return OAuthStartResult(user_code=device.user_code, verification_uri=device.verification_uri)


async def _poll_device(
    server: ServerRecord, endpoint: str, client_id: str, device: _Device
) -> None:
    expires = monotonic() + min(device.expires_in, _STATE_TTL)
    interval = max(device.interval, 1)
    try:
        async with registry.oauth_http_client() as client:
            while monotonic() + interval < expires:
                await asyncio.sleep(interval)
                response = await client.post(
                    endpoint,
                    data={
                        "grant_type": _DEVICE_GRANT,
                        "device_code": device.device_code,
                        "client_id": client_id,
                    },
                )
                if response.is_success:
                    await _save(
                        server, client_id, endpoint, _Tokens.model_validate(response.json())
                    )
                    return
                error = response.json().get("error")
                if error == "slow_down":
                    interval += 5
                elif error != "authorization_pending":
                    return
    except (httpx.HTTPError, ValueError, ProtocolError):
        return


def _read_grant(row: McpServer) -> _SavedGrant | None:
    if row.oauth_refs is None:
        return None
    return _SavedGrant.model_validate(row.oauth_refs)


async def _save(
    server: ServerRecord, client_id: str, endpoint: str, tokens: _Tokens
) -> _SavedGrant:
    async with open_session() as session:
        row = await session.get(McpServer, server.id)
        if row is None or row.url != server.url or row.auth != "oauth" or not row.enabled:
            raise ProtocolError("not_found", "MCP OAuth server configuration changed")
        previous = _read_grant(row)
        access_name = f"mcp/{server.id}/access"
        refresh_name = f"mcp/{server.id}/refresh"

        def store() -> None:
            backend = open_backend(Settings.load(), Paths.from_env())
            backend.set(access_name, tokens.access_token)
            register(access_name, tokens.access_token)
            if tokens.refresh_token is not None:
                backend.set(refresh_name, tokens.refresh_token)
                register(refresh_name, tokens.refresh_token)

        await asyncio.to_thread(store)
        grant = _SavedGrant(
            access_token=f"secret://{access_name}",
            refresh_token=f"secret://{refresh_name}"
            if tokens.refresh_token is not None
            else previous.refresh_token
            if previous is not None
            else None,
            client_id=client_id,
            token_endpoint=endpoint,
            expires_at=time() + max(tokens.expires_in, 0),
        )
        row.oauth_refs = grant.model_dump()
        await session.commit()
        return grant


async def access_token(server: ServerRecord) -> str:
    lock = _refresh_locks.setdefault(server.id, asyncio.Lock())
    async with lock:
        async with open_session() as session:
            row = await session.get(McpServer, server.id)
            if row is None or row.url != server.url or row.auth != "oauth" or not row.enabled:
                raise ProtocolError("not_found", "MCP OAuth server configuration changed")
            grant = _read_grant(row)
        if grant is None:
            raise ProtocolError("oauth_failed", "MCP server requires sign-in")
        if grant.expires_at <= time() + 30:
            if grant.refresh_token is None:
                raise ProtocolError("oauth_failed", "MCP authorization expired")
            values = await resolve_refs({"refresh_token": grant.refresh_token})
            tokens = await _exchange(
                grant.token_endpoint,
                {
                    "grant_type": "refresh_token",
                    "client_id": grant.client_id,
                    "refresh_token": values["refresh_token"],
                    "resource": server.url or "",
                },
            )
            grant = await _save(server, grant.client_id, grant.token_endpoint, tokens)
        return (await resolve_refs({"access_token": grant.access_token}))["access_token"]


async def shutdown() -> None:
    tasks = tuple(_device_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _states.clear()
    _refresh_locks.clear()
