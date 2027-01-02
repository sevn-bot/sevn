"""Async SQLite engine and programmatic Alembic upgrade."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast, override

import aiosqlite
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

if TYPE_CHECKING:
    from collections.abc import Callable
    from queue import SimpleQueue

    from alembic.config import Config

#: aiosqlite's own default.
_ITER_CHUNK_SIZE = 64


class _Connection(aiosqlite.Connection):
    """An aiosqlite connection that can be stopped more than once.

    SQLAlchemy closes the connection of a cancelled task in a helper task. When the task is
    cancelled again during that close, SQLAlchemy stops the connection at once and the
    helper's own stop comes second. aiosqlite's thread ends at the first stop and never
    answers the second, so the helper, and every task waiting for it, would hang for good:
    a host that is shutting down would not exit. Here all stops share one answer.
    """

    _tx: SimpleQueue[tuple[asyncio.Future[Any] | None, Callable[[], Any]]]

    def __init__(self, connector: Callable[[], sqlite3.Connection], iter_chunk_size: int) -> None:
        super().__init__(connector, iter_chunk_size)
        # As SQLAlchemy does for the connections it opens: never keep the process alive.
        self._thread.daemon = True
        self._stop_sent = False
        self._stop_answer: asyncio.Future[object] | None = None

    @override
    def stop(self) -> asyncio.Future[object] | None:
        if not self._stop_sent:
            self._stop_sent = True
            connection, self._connection = self._connection, None
            if connection is not None:
                # With ``_connection`` unset SQLAlchemy skips the cancelled task's rollback;
                # it would fail with "connection closed" and hide the cancellation.
                self._tx.put_nowait((None, connection.close))
            # aiosqlite does not say what its future holds; nothing here reads it.
            self._stop_answer = super().stop()  # pyright: ignore[reportUnknownMemberType]
        if self._stop_answer is None:
            return None
        # Shielded: one cancelled waiter must not cancel the answer of the others.
        return asyncio.shield(self._stop_answer)


def _open_connection(database: str, **options: Any) -> aiosqlite.Connection:
    """``aiosqlite.connect`` for :class:`_Connection`; the dialect chooses ``options``."""
    return _Connection(partial(sqlite3.connect, database, **options), _ITER_CHUNK_SIZE)


class _Cursor(Protocol):
    def execute(self, sql: str) -> object: ...

    def close(self) -> None: ...


class _DbapiConnection(Protocol):
    def cursor(self) -> _Cursor: ...


def utcnow() -> datetime:
    return datetime.now(UTC)


def apply_sqlite_pragmas(dbapi_connection: object) -> None:
    connection = cast("_DbapiConnection", dbapi_connection)
    cursor = connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


def on_sqlite_connect(dbapi_connection: object, _connection_record: object) -> None:
    apply_sqlite_pragmas(dbapi_connection)


def async_engine(url: str) -> AsyncEngine:
    engine = create_async_engine(
        url,
        poolclass=NullPool,
        connect_args={"timeout": 5, "async_creator_fn": _open_connection},
    )
    event.listen(engine.sync_engine, "connect", on_sqlite_connect)
    return engine


def sync_url(url: str) -> str:
    return url.replace("sqlite+aiosqlite://", "sqlite://", 1)


async def upgrade(url: str) -> None:
    await asyncio.to_thread(_upgrade_sync, url)


def _upgrade_sync(url: str) -> None:
    from alembic import command

    cfg = _alembic_config()
    cfg.set_main_option("sqlalchemy.url", sync_url(url).replace("%", "%%"))
    command.upgrade(cfg, "head")


def _alembic_config(start: Path | None = None) -> Config:
    from alembic.config import Config

    origin = Path(__file__).resolve() if start is None else start
    ini = _find_alembic_ini(origin)
    if ini is not None:
        return Config(str(ini))
    cfg = Config()
    cfg.set_main_option("script_location", str(_migrations_dir()))
    cfg.set_main_option("path_separator", "os")
    return cfg


def _migrations_dir() -> Path:
    return Path(__file__).resolve().parent / "migrations"


def _find_alembic_ini(start: Path) -> Path | None:
    """Nearest sevn alembic.ini above ``start``, or none when no owned ini exists."""
    migrations = _migrations_dir().resolve()
    for parent in start.resolve().parents:
        candidate = parent / "alembic.ini"
        if not candidate.is_file():
            continue
        if _resolved_script_location(candidate) == migrations:
            return candidate
    return None


def _resolved_script_location(ini: Path) -> Path | None:
    """Resolved ``script_location``, or none when the ini cannot be read as sevn's."""
    import configparser

    from alembic.config import Config
    from alembic.util.exc import CommandError

    try:
        location = Config(str(ini)).get_main_option("script_location")
    except (configparser.Error, CommandError, OSError, UnicodeError, ValueError):
        return None
    if location is None:
        return None
    return Path(location).resolve()
