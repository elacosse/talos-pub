"""Shared read-only SQLite connection and schema helpers for Talos observability."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

_TRACE_SUMMARY_COLS = (
    "trace_id",
    "channel",
    "kind",
    "backend",
    "model",
    "status",
    "error_summary",
    "duration_seconds",
    "created_at",
    "created_ts",
)


class DatabaseUnavailableError(RuntimeError):
    """Raised when the SQLite database file is missing or cannot be opened."""


class InvalidParameterError(ValueError):
    """Raised when a query or file parameter is invalid."""


@contextlib.contextmanager
def _connect_ro(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.is_file():
        raise DatabaseUnavailableError(f"Database not found: {resolved}")
    try:
        with contextlib.closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA query_only=ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            yield conn
    except sqlite3.Error as exc:
        raise DatabaseUnavailableError(f"Unable to open database: {exc}") from exc


def _table_columns(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [
        str(row["name"]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    ]
    schema: dict[str, set[str]] = {}
    for table in tables:
        escaped = table.replace('"', '""')
        cols = {str(r["name"]) for r in conn.execute(f'PRAGMA table_info("{escaped}")').fetchall()}
        schema[table] = cols
    return schema


def _has_cols(schema: dict[str, set[str]], table: str, *cols: str) -> bool:
    existing = schema.get(table)
    return existing is not None and all(col in existing for col in cols)


def _channel_epoch_stats(conn: sqlite3.Connection, schema: dict[str, set[str]]) -> dict[str, dict[str, int]]:
    if not _has_cols(schema, "messages", "channel", "epoch"):
        return {}
    epochs: dict[str, int] = {}
    if _has_cols(schema, "channel_epochs", "channel", "epoch"):
        for row in conn.execute("SELECT channel, epoch FROM channel_epochs").fetchall():
            epochs[str(row["channel"])] = int(row["epoch"])
    msg_channels = {str(r["channel"]) for r in conn.execute("SELECT DISTINCT channel FROM messages").fetchall()}
    stats: dict[str, dict[str, int]] = {}
    for ch in epochs.keys() | msg_channels:
        ep = epochs.get(ch, 0)
        count_row = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE channel = ? AND epoch = ?",
            (ch, ep),
        ).fetchone()
        stats[ch] = {"epoch": ep, "active_epoch_messages": int(count_row["c"])}
    return stats
