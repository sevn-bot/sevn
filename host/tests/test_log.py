"""Redacting loguru setup (D17, spec §12)."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve

if TYPE_CHECKING:
    from loguru import Message


@pytest.fixture
def captured_log(tmp_path: Path) -> Iterator[tuple[list[Message], Path]]:
    from sevn.log import logger, setup

    logger.remove()
    log_path = tmp_path / "sevnd.log"
    setup(level="DEBUG", json_file=log_path)
    found: list[Message] = []
    sink_id = logger.add(lambda message: found.append(message))
    try:
        yield found, log_path
    finally:
        logger.remove(sink_id)
        logger.complete()


def _secret(kind: str) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    def chunk(size: int, symbols: str = alphabet) -> str:
        return "".join(secrets.choice(symbols) for _ in range(size))

    if kind == "openai":
        return "sk-" + chunk(20)
    if kind == "anthropic":
        return "sk-ant-" + chunk(20)
    if kind == "github":
        return "ghp_" + chunk(20)
    if kind == "slack":
        return "xoxb-" + chunk(12)
    if kind == "bearer":
        return "Bearer " + chunk(12)
    if kind == "aws":
        return "AKIA" + chunk(16, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    raise AssertionError(kind)


def _assert_marker(
    found: list[Message],
    log_path: Path,
    value: str,
    marker: str,
) -> None:
    messages: list[str] = []
    extras: list[str] = []
    formatted: list[str] = []
    for item in found:
        record = item.record
        messages.append(str(record["message"]))
        extras.append(str(record["extra"]))
        formatted.append(str(item))
    file_text = log_path.read_text(encoding="utf-8")
    blob = "\n".join([*messages, *extras, *formatted, file_text])
    assert value not in blob
    assert any(marker in part for part in messages)
    assert any(marker in part for part in extras)
    assert marker in file_text


@pytest.mark.parametrize("kind", ["openai", "anthropic", "github", "slack", "bearer", "aws"])
def test_redacts_patterns(
    kind: str,
    captured_log: tuple[list[Message], Path],
) -> None:
    from sevn.log import logger

    found, log_path = captured_log
    value = _secret(kind)
    logger.bind(leak=value).warning("seen " + value)
    logger.complete()
    _assert_marker(found, log_path, value, "«redacted»")


def test_redacts_registered_secret(
    captured_log: tuple[list[Message], Path],
) -> None:
    from sevn.log import logger
    from sevn.secrets.registry import register

    found, log_path = captured_log
    value = secrets.token_urlsafe(24)
    register("opencode/api_key", value)
    logger.bind(leak=value).warning("seen " + value)
    logger.complete()
    _assert_marker(found, log_path, value, "«redacted:opencode/api_key»")


def test_stdlib_logging_is_intercepted(captured_log: tuple[list[Message], Path]) -> None:
    found, _log_path = captured_log
    logging.getLogger("uvicorn.error").warning("hi")
    matched = [
        item for item in found if item.record["name"] == "uvicorn.error" and "hi" in str(item)
    ]
    assert matched


def test_contextualize_binds_ids(captured_log: tuple[list[Message], Path]) -> None:
    from sevn.log import logger

    found, _log_path = captured_log
    with logger.contextualize(bot_id="bot_1", agent_id="agent_2"):
        logger.info("bound")
    extra = found[-1].record["extra"]
    assert extra["bot_id"] == "bot_1"
    assert extra["agent_id"] == "agent_2"


def test_exception_text_is_redacted(captured_log: tuple[list[Message], Path]) -> None:
    from sevn.log import logger
    from sevn.secrets.registry import register

    _found, log_path = captured_log
    value = secrets.token_urlsafe(24)
    register("opencode/api_key", value)
    try:
        raise RuntimeError(value)
    except RuntimeError:
        logger.exception("boom {secret}", secret=value)
    logger.complete()
    text = log_path.read_text(encoding="utf-8")
    assert value not in text
    assert "«redacted:opencode/api_key»" in text
    payload = json.loads(text.splitlines()[-1])
    assert "exception" in payload
    assert value not in payload["exception"]


def test_nested_extra_is_redacted(captured_log: tuple[list[Message], Path]) -> None:
    from sevn.log import logger
    from sevn.secrets.registry import register

    found, log_path = captured_log
    value = secrets.token_urlsafe(24)
    register("opencode/api_key", value)
    logger.bind(nested={"token": value}).warning("nested")
    logger.complete()
    text = log_path.read_text(encoding="utf-8")
    extra = str(found[-1].record["extra"])
    assert value not in text
    assert value not in extra
    assert "«redacted:opencode/api_key»" in text
    assert "«redacted:opencode/api_key»" in extra


def test_json_file_lines(captured_log: tuple[list[Message], Path]) -> None:
    from sevn.log import logger

    _found, log_path = captured_log
    logger.info("line-one")
    logger.complete()
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines
    for line in lines:
        payload = json.loads(line)
        assert {"time", "level", "message", "extra"} <= set(payload)


def test_share_link_secrets_are_redacted_from_access_lines(
    captured_log: tuple[list[Message], Path],
) -> None:
    """uvicorn's access log carries the request path, and a share path holds its secret."""
    from sevn.log import logger

    found, log_path = captured_log
    value = secrets.token_urlsafe(32)
    access = logging.getLogger("uvicorn.access")
    for path in (f"/share/shr_abc/{value}/data", f"/share/shr_abc/{value}"):
        access.info('%s - "%s %s HTTP/1.1" %d', "127.0.0.1", "GET", path, 200)
    logger.complete()
    messages = [str(item.record["message"]) for item in found]
    blob = "\n".join([*messages, log_path.read_text(encoding="utf-8")])
    assert value not in blob
    assert sum("/share/shr_abc/«redacted»" in message for message in messages) == 2


def _everything(found: list[Message], log_path: Path) -> str:
    from sevn.log import logger

    logger.complete()
    return "\n".join([*(str(item) for item in found), log_path.read_text(encoding="utf-8")])


@pytest.mark.parametrize(
    "name", ["openai", "anthropic", "mcp.client.streamable_http", "uvicorn.error", "any.library"]
)
@pytest.mark.parametrize("own_level", [False, True])
def test_library_debug_records_stay_out_at_debug_level(
    name: str,
    own_level: bool,
    captured_log: tuple[list[Message], Path],
) -> None:
    """Libraries dump request bodies at DEBUG, also when one turns its own logger up."""
    found, log_path = captured_log
    text = secrets.token_hex(16)
    library = logging.getLogger(name)
    before = library.level
    if own_level:
        library.setLevel(logging.DEBUG)
    try:
        library.debug("Request options: %s", {"messages": [text]})
        library.info("status line")
    finally:
        library.setLevel(before)
    blob = _everything(found, log_path)
    assert text not in blob
    assert "status line" in blob


async def test_database_and_socket_text_stays_out_at_debug_level(
    tmp_path: Path, captured_log: tuple[list[Message], Path]
) -> None:
    """The real libraries: SQL parameters and uvicorn's websocket frames."""
    found, log_path = captured_log
    text = secrets.token_hex(16)

    async with aiosqlite.connect(tmp_path / "probe.db") as db:
        cursor = await db.execute("SELECT ?", (text,))
        assert await cursor.fetchone() == (text,)

    async def echo(peer: ServerConnection) -> None:
        await peer.send(await peer.recv())

    # uvicorn hands this logger to the websockets library.
    log = logging.getLogger("uvicorn.error")
    async with serve(echo, "127.0.0.1", 0, logger=log) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}", logger=log) as client:
            await client.send(text)
            assert await client.recv() == text
    assert text not in _everything(found, log_path)


def test_sevn_debug_records_are_kept(captured_log: tuple[list[Message], Path]) -> None:
    from sevn.log import logger

    found, log_path = captured_log
    logger.debug("own detail")
    assert "own detail" in _everything(found, log_path)


def test_library_records_follow_a_higher_level(tmp_path: Path) -> None:
    from sevn.log import logger, setup

    log_path = tmp_path / "sevnd.log"
    setup(level="WARNING", json_file=log_path)
    logging.getLogger("any.library").info("quiet")
    logging.getLogger("any.library").warning("loud")
    logger.complete()
    text = log_path.read_text(encoding="utf-8")
    assert "quiet" not in text
    assert "loud" in text
