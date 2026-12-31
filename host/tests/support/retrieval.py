"""Seed committed memories and stored messages with chosen times, without a model."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from support.chat import db_path, mint_id

_START = datetime(2026, 6, 1, tzinfo=UTC)


def at(minute: int) -> str:
    """A stored timestamp ``minute`` minutes after a fixed start, as SQLAlchemy writes it."""
    moment = _START + timedelta(minutes=minute)
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


def seed_memory(
    home: Path, bot_id: str, text: str, *, minute: int = 0, tier: str = "recall"
) -> str:
    """Insert one committed memory and its search row. Returns the memory id."""
    memory_id = mint_id("mem_")
    with sqlite3.connect(db_path(home)) as connection:
        connection.execute(
            "INSERT INTO memories "
            "(id, bot_id, text, tier, origin, revision, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'bot', 1, ?, ?)",
            (memory_id, bot_id, text, tier, at(minute), at(minute)),
        )
        connection.execute("INSERT INTO memories_fts (id, text) VALUES (?, ?)", (memory_id, text))
    return memory_id


def seed_message(
    home: Path,
    *,
    thread_id: str,
    agent_id: str,
    turn_id: str,
    text: str,
    minute: int = 0,
    role: str = "user",
    hidden: bool = False,
) -> str:
    """Insert one stored message. The table's triggers index it. Returns the message id."""
    message_id = mint_id("msg_")
    with sqlite3.connect(db_path(home)) as connection:
        connection.execute(
            "INSERT INTO messages "
            "(id, thread_id, turn_id, agent_id, role, author, parts, created_at, hidden) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                thread_id,
                turn_id,
                agent_id,
                role,
                role,
                json.dumps([{"type": "text", "text": text}]),
                at(minute),
                hidden,
            ),
        )
    return message_id
