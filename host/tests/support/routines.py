"""Routine RPC calls for tests."""

from typing import Any

from support.chat import mint_id, ok, request


async def call(client: Any, method: str, *, mutating: bool = True, **params: object) -> dict:
    if mutating:
        params["op_id"] = mint_id("op_")
    frame, _ = await request(client, method, params)
    return ok(frame)


def open_rpc(ws: Any, token: str) -> None:
    from support.memory import hello_frame

    ws.send_json(hello_frame())
    ws.send_json({"t": "auth", "token": token})
    assert ws.receive_json()["t"] == "welcome"


def rpc(ws: Any, method: str, *, mutating: bool = True, **params: object) -> dict:
    req_id = mint_id("req_")
    if mutating:
        params["op_id"] = mint_id("op_")
    ws.send_json({"t": "req", "id": req_id, "m": method, "p": params})
    while True:
        response = ws.receive_json()
        if response.get("t") == "res" and response.get("id") == req_id:
            return response
