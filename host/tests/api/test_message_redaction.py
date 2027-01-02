"""Chat text keeps ordinary words, and still loses registered secrets and real key shapes."""

from __future__ import annotations

import secrets

import pytest
from support.chat import connected, fetch_all, load_modules, mint_id, ok, request

_PROSE = [
    "compare risk-management-strategy-options with last year",
    "use a task-driven-development-cycle here",
    "Bearer authentication is standard for this API",
    "the disk-encryption-at-rest-policy page",
]


def _letters(count: int) -> str:
    return "".join(secrets.choice("abcdefghijkmnop") for _ in range(count))


@pytest.mark.parametrize("text", _PROSE)
def test_ordinary_words_are_kept(text: str) -> None:
    from sevn.domain.routing import _question_answer
    from sevn.log import redact_message

    assert redact_message(text) == text
    assert _question_answer({}, option_id=None, text=text) == (text, {"text": text})
    options: dict[str, object] = {"options": [{"id": "one", "label": text}]}
    assert _question_answer(options, option_id="one", text=None)[0] == text


@pytest.mark.parametrize("text", _PROSE)
def test_words_survive_a_handoff_and_a_bot_message(text: str) -> None:
    from sevn.runtime.transfer import build_transfer
    from sevn.secrets.registry import scoped_secret
    from sevn.tools.bots import new_peer_job

    secret = secrets.token_urlsafe(24)
    with scoped_secret("fixture", secret):
        packet = build_transfer(
            messages=[f"user: {text} {secret}"],
            work_steps=[f"read_file: {text} {secret}"],
            instructions=text,
        )
        job = new_peer_job("bot_fixture", "agent_fixture", f"{text} {secret}")
    assert f"user: {text} «redacted:fixture»" in packet
    assert f"read_file: {text} «redacted:fixture»" in packet
    assert packet.endswith(f"Instructions\n{text}")
    assert job.text == f"{text} «redacted:fixture»"


@pytest.mark.parametrize(
    "value",
    [
        "sk-" + _letters(24),
        "sk-ant-" + secrets.token_urlsafe(24),
        "Bearer " + secrets.token_hex(16),
        "Bearer a1" + _letters(8),
        "Bearer " + _letters(32),
        "ghp_" + secrets.token_hex(16),
        "xoxb-" + secrets.token_hex(8),
        "AKIA" + "Q7" * 8,
    ],
    ids=["sk", "sk-ant", "hex", "short", "long", "github", "slack", "aws"],
)
@pytest.mark.parametrize(
    "before", ["", "key=", '"', "(", "my key: "], ids=["bare", "equals", "quote", "paren", "words"]
)
def test_key_shapes_are_still_redacted(value: str, before: str) -> None:
    from sevn.log import redact_message

    assert value.removeprefix("Bearer ") not in redact_message(f"{before}{value} thanks")


async def test_sent_message_keeps_words_and_loses_registered_secret(tmp_path, monkeypatch) -> None:
    from sevn.secrets.registry import register

    load_modules("sevn.api.bots", "sevn.api.messages")
    secret = f"correct-{_letters(8)}-staple"
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = ok(
            (await request(client, "bots.create", {"name": "Words", "op_id": mint_id("op_")}))[0]
        )
        register("fixture", secret)
        sent = ok(
            (
                await request(
                    client,
                    "messages.send",
                    {
                        "bot_id": bot["id"],
                        "text": f"{_PROSE[0]} {secret}",
                        "op_id": mint_id("op_"),
                    },
                )
            )[0]
        )
        [row] = fetch_all(tmp_path, "SELECT text FROM jobs WHERE id=?", (sent["job_id"],))
    assert row["text"] == f"{_PROSE[0]} «redacted:fixture»"
