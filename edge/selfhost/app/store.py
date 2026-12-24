"""SQLite store for the self-hosted edge (plan 0080 D5).

The only durable edge state is ``host_id -> host pubkey``; presence/routing live in memory and
bodies, tokens and envelopes are never stored.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


class HostStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS hosts ( host_id TEXT PRIMARY KEY, pubkey TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def put(self, host_id: str, pubkey: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO hosts (host_id, pubkey) VALUES (?, ?)"
                " ON CONFLICT(host_id) DO UPDATE SET pubkey = excluded.pubkey",
                (host_id, pubkey),
            )

    def get(self, host_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT pubkey FROM hosts WHERE host_id = ?", (host_id,)
            ).fetchone()
        return None if row is None else str(row[0])
