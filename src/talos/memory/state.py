"""SQLite operational state store for memory dreaming cursors and hashes."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class DreamState:
    scope: str
    last_message_id: int = 0
    last_input_hash: str = ""
    last_dream_at: str = ""
    last_status: str = ""
    last_error: str = ""
    batch_cap: int = 0
    blocked_message_id: int = 0


class MemoryDreamStateStore:
    def __init__(self, db_path: Path | str = "talos.db") -> None:
        self.db_path = str(db_path)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_dream_state (
                    scope TEXT PRIMARY KEY,
                    last_message_id INTEGER NOT NULL DEFAULT 0,
                    last_input_hash TEXT NOT NULL DEFAULT '',
                    last_dream_at TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_dream_journal (scope_key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_dream_state)")}
            for name in ("batch_cap", "blocked_message_id"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE memory_dream_state ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> DreamState:
        return DreamState(
            scope=str(row["scope"]),
            last_message_id=int(row["last_message_id"]),
            last_input_hash=str(row["last_input_hash"]),
            last_dream_at=str(row["last_dream_at"]),
            last_status=str(row["last_status"]),
            last_error=str(row["last_error"]),
            batch_cap=int(row["batch_cap"]),
            blocked_message_id=int(row["blocked_message_id"]),
        )

    def get_state(self, scope: str) -> DreamState | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memory_dream_state WHERE scope = ?", (scope,)).fetchone()
        return self._row_to_state(row) if row is not None else None

    def list_states(self) -> list[DreamState]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM memory_dream_state ORDER BY scope ASC").fetchall()
        return [self._row_to_state(row) for row in rows]

    def save_state(
        self,
        scope: str,
        *,
        last_message_id: int = 0,
        last_input_hash: str = "",
        last_dream_at: str | None = None,
        last_status: str = "ok",
        last_error: str = "",
        batch_cap: int = 0,
        blocked_message_id: int = 0,
    ) -> DreamState:
        ts = last_dream_at if last_dream_at is not None else datetime.now().astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memory_dream_state
                    (scope, last_message_id, last_input_hash, last_dream_at, last_status, last_error, batch_cap, blocked_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    last_message_id = excluded.last_message_id,
                    last_input_hash = excluded.last_input_hash,
                    last_dream_at = excluded.last_dream_at,
                    last_status = excluded.last_status,
                    last_error = excluded.last_error,
                    batch_cap = excluded.batch_cap,
                    blocked_message_id = excluded.blocked_message_id
                """,
                (scope, last_message_id, last_input_hash, ts, last_status, last_error, batch_cap, blocked_message_id),
            )
        return DreamState(
            scope=scope,
            last_message_id=last_message_id,
            last_input_hash=last_input_hash,
            last_dream_at=ts,
            last_status=last_status,
            last_error=last_error,
            batch_cap=batch_cap,
            blocked_message_id=blocked_message_id,
        )

    def latest_message_id(self, channel: str) -> int:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT MAX(id) AS max_id FROM messages WHERE channel = ?", (channel,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return 0
            raise
        return int(row["max_id"]) if row is not None and row["max_id"] is not None else 0

    def count_new_messages(self, channel: str, after_id: int) -> int:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM messages WHERE channel = ? AND id > ?",
                    (channel, after_id),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return 0
            raise
        return int(row["cnt"]) if row is not None else 0

    def fetch_message_batch(
        self,
        channel: str,
        after_id: int,
        *,
        max_messages: int,
        max_chars: int,
    ) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE channel = ? AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (channel, after_id, max_messages),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return []
            raise
        batch: list[dict[str, Any]] = []
        total_chars = 0
        single_cap = max(1, max_chars - 40)
        for row in rows:
            content = str(row["content"])
            if len(content) > single_cap and batch:
                break
            entry_len = len(content) + 40
            if batch and total_chars + entry_len > max_chars:
                break
            batch.append(
                {
                    "id": int(row["id"]),
                    "role": str(row["role"]),
                    "content": content,
                    "created_at": str(row["created_at"]),
                }
            )
            total_chars += entry_len
        return batch

    def seed_channel_cursor(self, channel: str) -> DreamState:
        scope = f"channel:{channel}"
        existing = self.get_state(scope)
        if existing is not None:
            return existing
        return self.save_state(scope, last_message_id=self.latest_message_id(channel), last_status="seeded")
