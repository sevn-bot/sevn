from __future__ import annotations

import secrets

import pytest
from pydantic import BaseModel, field_validator
from support.canary import canary, note_model_request
from support.chat import connected, drain, error_body, fetch_all, mint_id, ok, poll_rows, request
from support.genui import (
    assert_absent,
    caps_session,
    pending_secret,
    scripted_turn,
    secret_call,
    start_turn,
    submit,
)

pytestmark = pytest.mark.xfail(reason="green after W4", strict=False)


async def test_value_absent_everywhere(tmp_path, monkeypatch):
    value = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, sender):
        viewer = await caps_session(host, [])
        with canary() as capture, scripted_turn(secret_call()) as results:
            capture.watch(viewer)
            _, job_id = await start_turn(host, sender)
            request_id = await pending_secret(tmp_path)
            receipt = ok(await submit(sender, request_id, value))
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
            replay, earlier = await request(viewer, "sync.since", {"seq": 0})
            ok(replay)
            frames = earlier + await drain(viewer)
            note_model_request({"returns": [result.content for result in results]})
            capture.assert_absent(value)
        assert frames
        assert_absent(value, receipt, replay, frames, results)


async def test_sensitive_method_params_never_reach_sinks(tmp_path, monkeypatch):
    from sevn.contracts.errors import ProtocolError
    from sevn.log import redact_string
    from sevn.protocol.registry import _registry, method

    secret = secrets.token_urlsafe(24)
    method_name = "test.sensitive_probe"
    sees: list[str] = []

    class Params(BaseModel):
        op_id: str
        value: str
        phase: str

        @field_validator("phase")
        @classmethod
        def fail_validation(cls, phase: str) -> str:
            if phase == "invalid":
                raise ValueError(f"validation details: {secret}")
            return phase

    class Result(BaseModel):
        status: str

    @method(method_name, params=Params, result=Result, mutating=True, sensitive=True)
    async def probe(_ctx, params):
        if params.value in redact_string(params.value):
            raise AssertionError("sensitive value was not registered before dispatch")
        sees.append(params.value)
        if params.phase == "exception":
            raise ProtocolError("fixture_error", f"handler details: {params.value}")
        return Result(status="saved")

    try:
        async with connected(tmp_path, monkeypatch) as (_, client):
            with canary() as capture:
                replies = []
                for phase in ("invalid", "exception", "saved"):
                    params = {"op_id": mint_id("op_"), "value": secret, "phase": phase}
                    replies.append((await request(client, method_name, params))[0])
                assert error_body(replies[0])["code"] == "invalid_params"
                assert error_body(replies[1])["code"] == "fixture_error"
                assert ok(replies[2]) == {"status": "saved"}
                assert sees == [secret, secret]
                records = fetch_all(tmp_path, "SELECT * FROM op_log WHERE method=?", (method_name,))
                assert records
                assert all(row["result"] in (None, "", "{}", "null") for row in records)
                capture.assert_absent(secret)
                assert_absent(secret, replies, [tuple(row) for row in records])
    finally:
        _registry.pop(method_name, None)
