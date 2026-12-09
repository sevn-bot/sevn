"""Disposable turn and wire helpers for the 0040 RED contracts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from sevn.runtime.models import use_model
from sevn.runtime.worker import bind

from support.chat import load_modules, mint_id, ok, poll_rows, request
from support.memory import hello_frame, recv_frame, send_frame


@contextmanager
def scripted_turn(*calls: tuple[str, dict[str, Any]]) -> Iterator[list[ToolReturnPart]]:
    pending = iter(calls)
    results: list[ToolReturnPart] = []

    async def respond(messages, _info):
        results[:] = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        call = next(pending, None)
        if call is None:
            return ModelResponse(parts=[TextPart("turn complete")])
        name, args = call
        return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=mint_id("call_"))])

    use_model(FunctionModel(respond))
    try:
        yield results
    finally:
        use_model(None)


async def start_turn(host, client, *, runtime: str = "pydantic_ai") -> tuple[str, str]:
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    bind(host.hub)
    created = ok(
        (
            await request(
                client,
                "bots.create",
                {
                    "name": mint_id("fixture_"),
                    "runtime": runtime,
                    "op_id": mint_id("op_"),
                },
            )
        )[0]
    )
    bot_id = created["id"]
    sent = ok(
        (
            await request(
                client,
                "messages.send",
                {
                    "bot_id": bot_id,
                    "text": "Run the test tool",
                    "op_id": mint_id("op_"),
                },
            )
        )[0]
    )
    return bot_id, sent["job_id"]


async def caps_session(host, caps: list[str]):
    client, _session = host.open()
    await send_frame(client, {**hello_frame(), "caps": caps})
    await send_frame(client, {"t": "auth", "token": host.token})
    assert (await recv_frame(client))["t"] == "welcome"
    return client


def messages(text: str = "A button", *, count: int = 2) -> list[dict[str, Any]]:
    catalog = "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
    nodes: list[dict[str, Any]] = [
        {"id": "root", "component": "Column", "children": [f"node-{i}" for i in range(count - 1)]},
        *[{"id": f"node-{i}", "component": "Text", "text": text} for i in range(count - 1)],
    ]
    return [
        {"version": "v0.9", "createSurface": {"surfaceId": "example", "catalogId": catalog}},
        {"version": "v0.9", "updateComponents": {"surfaceId": "example", "components": nodes}},
    ]


def assert_absent(value: str, *captures: object) -> None:
    if any(value in str(capture) for capture in captures):
        raise AssertionError("generated secret appeared outside its storage boundary")


async def wait_for_event(client, event: str) -> dict[str, Any]:
    for _ in range(100):
        frame = await recv_frame(client, seconds=5)
        if frame.get("k") == event:
            return frame
    raise AssertionError(f"missing event {event}")


def secret_call(*, kind="api_key", scope="host"):
    return "secret.request", {"name": "demo-key", "label": "Demo key", "kind": kind, "scope": scope}


async def pending_secret(home):
    [row] = await poll_rows(
        home, "SELECT id FROM secret_requests WHERE status=?", ("pending",), bool
    )
    return row["id"]


async def submit(client, request_id, value, *, op_id=None):
    return (
        await request(
            client,
            "secret.submit",
            {
                "request_id": request_id,
                "value": value,
                "op_id": op_id or mint_id("op_"),
            },
        )
    )[0]


@asynccontextmanager
async def mcp_tools(deps):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sevn.mcp_bridge.server import open_bridge

    async with (
        open_bridge(deps) as bridge,
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {bridge.bearer}"}) as client,
        streamable_http_client(bridge.url, http_client=client) as (read, write, _),
        ClientSession(read, write) as mcp,
    ):
        await mcp.initialize()
        yield mcp
