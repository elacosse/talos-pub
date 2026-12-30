"""Integration sync and webhook state mixin for ConversationStore."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any


class IntegrationStoreMixin:
    _connect: Callable[[], contextlib.AbstractContextManager[sqlite3.Connection]]

    def claim_webhook_event(self, event_id: str, event_type: str, note_id: str) -> bool:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO webhook_events (event_id, event_type, note_id, processed_at) VALUES (?, ?, ?, ?)",
                    (event_id, event_type, note_id, ts),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def event_is_claimed(self, event_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM webhook_events WHERE event_id = ?", (event_id,)).fetchone() is not None

    def granola_file_state(self, note_id: str) -> tuple[str, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT rel_path, content_hash FROM granola_file_state WHERE note_id=?", (note_id,)
            ).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    def save_granola_file_state(self, note_id: str, rel_path: str, content_hash: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO granola_file_state (note_id, rel_path, content_hash) VALUES (?, ?, ?) "
                "ON CONFLICT(note_id) DO UPDATE SET rel_path=excluded.rel_path, content_hash=excluded.content_hash",
                (note_id, rel_path, content_hash),
            )

    def granola_conflicts(self) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT event_id, note_id, rel_path, content_hash FROM granola_conflicts").fetchall()
        return [dict(row) for row in rows]

    def save_granola_conflict(self, event_id: str, note_id: str, rel_path: str, content_hash: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM granola_conflicts WHERE note_id=?", (note_id,))
            conn.execute(
                "INSERT INTO granola_conflicts (event_id, note_id, rel_path, content_hash) VALUES (?, ?, ?, ?)",
                (event_id, note_id, rel_path, content_hash),
            )

    def clear_granola_conflict(self, event_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM granola_conflicts WHERE event_id=?", (event_id,))

    def poll_started(self, integration: str) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO poll_status (integration, state, last_attempt) VALUES (?, 'running', ?) "
                "ON CONFLICT(integration) DO UPDATE SET state='running', last_attempt=excluded.last_attempt",
                (integration, now),
            )

    def poll_succeeded(self, integration: str, count: int) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE poll_status SET state='healthy', last_success=?, last_count=?, error_category=NULL "
                "WHERE integration=?",
                (now, count, integration),
            )

    def poll_failed(self, integration: str, category: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE poll_status SET state='failed', error_category=? WHERE integration=?",
                (category, integration),
            )

    def zotero_snapshot(self, group_id: str) -> tuple[int | None, dict[str, dict[str, Any]]]:
        with self._connect() as conn:
            version = conn.execute(
                "SELECT library_version FROM zotero_sync_versions WHERE group_id=?", (group_id,)
            ).fetchone()
            rows = conn.execute(
                "SELECT item_key, item_json FROM zotero_sync_items WHERE group_id=?", (group_id,)
            ).fetchall()
        return (int(version[0]) if version else None, {str(r[0]): json.loads(r[1]) for r in rows})

    def save_zotero_snapshot(self, group_id: str, version: int, items: dict[str, dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM zotero_sync_items WHERE group_id=?", (group_id,))
            conn.executemany(
                "INSERT INTO zotero_sync_items (group_id, item_key, item_json) VALUES (?, ?, ?)",
                [(group_id, key, json.dumps(item, ensure_ascii=False)) for key, item in items.items()],
            )
            conn.execute(
                "INSERT INTO zotero_sync_versions (group_id, library_version) VALUES (?, ?) "
                "ON CONFLICT(group_id) DO UPDATE SET library_version=excluded.library_version",
                (group_id, version),
            )
