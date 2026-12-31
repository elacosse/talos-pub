"""Persistent channel conversations, tool logs, and integration state."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Collection, Iterator
from datetime import datetime
from pathlib import Path

from .integration_store import IntegrationStoreMixin
from .trace_store import TraceStoreMixin


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


class ConversationStore(TraceStoreMixin, IntegrationStoreMixin):
    def __init__(self, db_path: Path | str = "talos.db", *, read_only: bool = False) -> None:
        self.db_path = str(db_path)
        self.read_only = read_only
        if read_only:
            if not Path(self.db_path).exists():
                raise FileNotFoundError(f"Database not found: {self.db_path}")
        else:
            self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            uri = f"{Path(self.db_path).resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        else:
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
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS channel_epochs (
                    channel TEXT PRIMARY KEY,
                    epoch INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    channel,
                    role,
                    content,
                    created_at
                );
                CREATE TABLE IF NOT EXISTS tool_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    result_preview TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    model TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_attachments (
                    message_id INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS webhook_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS poll_status (
                    integration TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    last_attempt TEXT,
                    last_success TEXT,
                    last_count INTEGER,
                    error_category TEXT
                );
                CREATE TABLE IF NOT EXISTS zotero_sync_versions (
                    group_id TEXT PRIMARY KEY,
                    library_version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zotero_sync_items (
                    group_id TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    item_json TEXT NOT NULL,
                    PRIMARY KEY (group_id, item_key)
                );
                CREATE TABLE IF NOT EXISTS granola_file_state (
                    note_id TEXT PRIMARY KEY,
                    rel_path TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS granola_conflicts (
                    event_id TEXT PRIMARY KEY,
                    note_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    model TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_summary TEXT NOT NULL DEFAULT '',
                    duration_seconds REAL NOT NULL DEFAULT 0.0,
                    session_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    created_ts REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trace_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trace_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            _ensure_column(conn, "tool_logs", "trace_id", "TEXT")
            _ensure_column(conn, "tool_logs", "is_error", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(conn, "tool_logs", "duration_ms", "REAL")
            _ensure_column(conn, "model_calls", "trace_id", "TEXT")
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_traces_created_ts ON traces(created_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_traces_channel_created ON traces(channel, created_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_traces_status_created ON traces(status, created_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_trace_events_trace_seq ON trace_events(trace_id, seq, id);
                CREATE INDEX IF NOT EXISTS idx_model_calls_trace ON model_calls(trace_id);
                CREATE INDEX IF NOT EXISTS idx_tool_logs_trace ON tool_logs(trace_id);
                """
            )

    def get_epoch(self, channel: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT epoch FROM channel_epochs WHERE channel = ?",
                (channel,),
            ).fetchone()
            return int(row["epoch"]) if row else 0

    def increment_epoch(self, channel: str) -> int:
        next_epoch = self.get_epoch(channel) + 1
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_epochs (channel, epoch)
                VALUES (?, ?)
                ON CONFLICT(channel) DO UPDATE SET epoch = excluded.epoch
                """,
                (channel, next_epoch),
            )
        return next_epoch

    def add_message(self, channel: str, role: str, content: str, now_iso: str | None = None) -> int:
        epoch = self.get_epoch(channel)
        ts = now_iso or datetime.now().astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO messages (channel, epoch, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (channel, epoch, role, content, ts),
            )
            conn.execute(
                "INSERT INTO messages_fts (channel, role, content, created_at) VALUES (?, ?, ?, ?)",
                (channel, role, content, ts),
            )
            return int(cur.lastrowid or 0)

    def last_assistant_channel(self, eligible_channels: Collection[str]) -> str | None:
        channels = sorted(set(eligible_channels))
        if not channels:
            return None
        placeholders = ", ".join("?" for _ in channels)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT channel FROM messages WHERE role = 'assistant' "
                f"AND channel IN ({placeholders}) ORDER BY id DESC LIMIT 1",
                channels,
            ).fetchone()
        return str(row["channel"]) if row else None

    def get_recent_messages(self, channel: str, limit: int = 20) -> list[dict[str, str]]:
        if limit <= 0:
            return []
        epoch = self.get_epoch(channel)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at
                FROM messages
                WHERE channel = ? AND epoch = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (channel, epoch, limit),
            ).fetchall()
        return [
            {"role": str(r["role"]), "content": str(r["content"]), "created_at": str(r["created_at"])}
            for r in reversed(rows)
        ]

    def search_history(self, channel: str, query: str, limit: int = 10) -> list[dict[str, str]]:
        tokens = [t for t in query.replace('"', " ").split() if t.strip()]
        if not tokens:
            return []
        safe_fts_query = " ".join(f'"{t}"' for t in tokens)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at
                FROM messages_fts
                WHERE channel = ? AND messages_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (channel, safe_fts_query, limit),
            ).fetchall()
        return [
            {"role": str(r["role"]), "content": str(r["content"]), "created_at": str(r["created_at"])} for r in rows
        ]

    def add_attachments(self, message_id: int, attachments: list[tuple[str, str]]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO message_attachments (message_id, path, digest) VALUES (?, ?, ?)",
                [(message_id, path, digest) for path, digest in attachments],
            )

    def recent_messages_with_attachments(
        self, channel: str, limit: int = 20
    ) -> tuple[list[dict[str, str]], list[list[tuple[str, str]]]]:
        if limit <= 0:
            return [], []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM messages WHERE channel = ? AND epoch = ? ORDER BY id DESC LIMIT ?",
                (channel, self.get_epoch(channel), limit),
            ).fetchall()
            history = [
                {"role": str(r["role"]), "content": str(r["content"]), "created_at": str(r["created_at"])}
                for r in reversed(rows)
            ]
            attachments = [
                [
                    (str(a["path"]), str(a["digest"]))
                    for a in conn.execute(
                        "SELECT path, digest FROM message_attachments WHERE message_id = ? ORDER BY rowid", (row["id"],)
                    )
                ]
                for row in reversed(rows)
            ]
            return history, attachments
