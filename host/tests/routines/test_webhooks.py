"""Signed webhook ingress and one-time secret reveal through the host."""

import hashlib
import hmac
import json
import secrets
from importlib import import_module
from pathlib import Path

import pytest
from support.canary import canary
from support.chat import fetch_all, ok
from support.routines import open_rpc, rpc
from typer.testing import CliRunner

BODY = b'{"message":"Synthetic delivery"}'


def signed(secret: str, body: bytes = BODY, delivery: str = "delivery-1") -> dict[str, str]:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Sevn-Signature": f"sha256={digest}", "X-Sevn-Delivery": delivery}


@pytest.fixture
def webhook(host_app: tuple) -> tuple:
    _, token, client = host_app
    with client.websocket_connect("/ws") as ws:
        open_rpc(ws, token)
        bot = ok(rpc(ws, "bots.create", name="Webhook Test"))
        reveal = ok(
            rpc(
                ws,
                "routines.create",
                bot_id=bot["id"],
                name="Hook",
                text="Review this delivery.",
                trigger_kind="webhook",
            )
        )
    assert len(reveal["route_id"]) == 22
    assert isinstance(reveal["secret"], str) and reveal["secret"]
    return client, f"/hooks/{reveal['route_id']}", reveal["secret"], bot["id"]


def test_valid_signature_202_creates_job(webhook: tuple, tmp_path: Path) -> None:
    client, path, secret, _ = webhook
    response = client.post(path, headers=signed(secret), content=BODY)
    assert response.status_code == 202
    (row,) = fetch_all(
        tmp_path, "SELECT origin, attachments FROM jobs WHERE id=?", (response.json()["job_id"],)
    )
    assert row["origin"] == "webhook"
    assert "Synthetic delivery" in row["attachments"]
    assert "untrusted" in row["attachments"]


def test_bad_signature_401(webhook: tuple, tmp_path: Path) -> None:
    client, path, _, _ = webhook
    response = client.post(path, headers=signed(secrets.token_urlsafe(32)), content=BODY)
    assert response.status_code == 401
    assert fetch_all(tmp_path, "SELECT id FROM jobs") == []


def test_duplicate_delivery_200_no_job(webhook: tuple, tmp_path: Path) -> None:
    client, path, secret, _ = webhook
    assert client.post(path, headers=signed(secret), content=BODY).status_code == 202
    duplicate = client.post(path, headers=signed(secret), content=BODY)
    assert duplicate.status_code == 200 and duplicate.json() == {"duplicate": True}
    assert len(fetch_all(tmp_path, "SELECT id FROM jobs")) == 1
    assert len(fetch_all(tmp_path, "SELECT delivery_id FROM webhook_receipts")) == 1


def test_body_over_1mib_413(webhook: tuple, tmp_path: Path) -> None:
    client, path, secret, _ = webhook
    big = b"x" * (1024 * 1024 + 1)
    assert client.post(path, headers=signed(secret, big), content=big).status_code == 413
    assert fetch_all(tmp_path, "SELECT id FROM jobs") == []


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("X-Sevn-Signature", None),
        ("X-Sevn-Signature", "md5=" + "a" * 64),
        ("X-Sevn-Signature", "sha256=" + "g" * 64),
        ("X-Sevn-Delivery", None),
        ("X-Sevn-Delivery", ""),
    ],
)
def test_missing_or_malformed_headers_401(
    webhook: tuple,
    tmp_path: Path,
    header: str,
    value: str | None,
) -> None:
    client, path, secret, _ = webhook
    headers = signed(secret)
    if value is None:
        del headers[header]
    else:
        headers[header] = value
    assert client.post(path, headers=headers, content=BODY).status_code == 401
    assert fetch_all(tmp_path, "SELECT id FROM jobs") == []


@pytest.mark.parametrize(("unknown", "expected"), [(False, 202), (True, 404)])
def test_compare_digest_used_for_known_and_unknown_route(
    webhook: tuple,
    monkeypatch: pytest.MonkeyPatch,
    unknown: bool,
    expected: int,
) -> None:
    client, path, secret, _ = webhook
    module = import_module("sevn.routines.webhooks")
    compare = hmac.compare_digest
    calls = []

    def recorded(first: str | bytes, second: str | bytes) -> bool:
        calls.append((first, second))
        return compare(first, second)

    monkeypatch.setattr(module.hmac, "compare_digest", recorded)
    if unknown:
        path = "/hooks/" + secrets.token_urlsafe(16)
    assert client.post(path, headers=signed(secret), content=BODY).status_code == expected
    assert any(len(first) == len(second) for first, second in calls)


def test_guard_runs_before_hooks_route(webhook: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    client, path, secret, _ = webhook
    module = import_module("sevn.routines.webhooks")

    def unexpected(*_args: object) -> bool:
        pytest.fail("hook ran before validating Host")

    monkeypatch.setattr(module.hmac, "compare_digest", unexpected)
    assert (
        client.post(
            path, headers={"Host": "foreign.invalid", **signed(secret)}, content=BODY
        ).status_code
        == 403
    )


def test_injection_flag_on_payload(
    webhook: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.decisions import registry

    async def suspicious(point: str, _question: str, _text: str) -> float:
        assert point == "inbound.injection"
        return 0.99

    monkeypatch.setattr(registry, "noul_score", suspicious)
    client, path, secret, _ = webhook
    response = client.post(path, headers=signed(secret), content=BODY)
    assert response.status_code == 202
    (row,) = fetch_all(
        tmp_path, "SELECT attachments FROM jobs WHERE id=?", (response.json()["job_id"],)
    )
    assert 'flagged="injection"' in json.dumps(
        json.loads(row["attachments"]), ensure_ascii=False
    ).replace('\\"', '"')


@pytest.mark.xfail(
    strict=False, reason="green after WV F3: failed job does not leave an empty lane"
)
def test_receipt_and_job_atomic(webhook: tuple, tmp_path: Path) -> None:
    import sqlite3

    client, path, secret, bot_id = webhook
    with sqlite3.connect(tmp_path / "sevn.db") as db:
        db.execute("""
            CREATE TRIGGER reject_webhook BEFORE INSERT ON jobs WHEN NEW.origin='webhook'
            BEGIN SELECT RAISE(ABORT,'flaky job insert'); END
            """)
    client._transport.raise_server_exceptions = False
    try:
        assert client.post(path, headers=signed(secret), content=BODY).status_code >= 500
    finally:
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute("DROP TRIGGER reject_webhook")
    assert fetch_all(tmp_path, "SELECT delivery_id FROM webhook_receipts") == []
    assert fetch_all(tmp_path, "SELECT id FROM agents WHERE bot_id=?", (bot_id,)) == []
    assert fetch_all(tmp_path, "SELECT id FROM threads WHERE bot_id=?", (bot_id,)) == []
    assert client.post(path, headers=signed(secret), content=BODY).status_code == 202


def test_secret_shown_once(host_app: tuple) -> None:
    from sevn.decisions.base import redact_text

    _, token, client = host_app
    with canary() as capture, client.websocket_connect("/ws") as ws:
        open_rpc(ws, token)
        bot = ok(rpc(ws, "bots.create", name="Reveal test"))
        params = dict(
            bot_id=bot["id"],
            name="Hook",
            text="Review.",
            trigger_kind="webhook",
            op_id=f"op_{secrets.token_hex(8)}",
        )
        reveal = ok(rpc(ws, "routines.create", mutating=False, **params))
        secret = reveal["secret"]
        if secret in redact_text(f"Dictated webhook key: {secret}"):
            pytest.fail("the running host did not register the signing key for redaction")
        replay = rpc(ws, "routines.create", mutating=False, **params)
        listing = ok(rpc(ws, "routines.list", mutating=False, bot_id=bot["id"]))
        assert secret not in json.dumps(replay)
        assert secret not in json.dumps(listing)
        capture.assert_absent(secret)


@pytest.mark.parametrize("show", [False, True])
def test_webhook_secret_not_printed_without_tty(webhook: tuple, show: bool) -> None:
    from sevn.cli import app

    _, _, _, bot_id = webhook
    command = [
        "routine",
        "create",
        "--bot",
        bot_id,
        "--trigger-kind",
        "webhook",
        "--name",
        "CLI",
        "--text",
        "Check.",
    ]
    if show:
        command.append("--show-secret")
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    result_body = json.loads(result.stdout)
    assert len(result_body["route_id"]) == 22
    assert ("secret" in result_body) == show
