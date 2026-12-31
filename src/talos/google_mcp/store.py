"""SQLite persistence for Google Workspace MCP approval requests."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..tracing import current_trace_id


class GoogleMCPApprovalStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS google_mcp_approvals (
                    approval_id TEXT PRIMARY KEY,
                    service TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    authorized_user_id INTEGER NOT NULL,
                    origin_trace_id TEXT,
                    chat_id INTEGER,
                    topic_id INTEGER,
                    telegram_message_id INTEGER,
                    talos_tool_name TEXT NOT NULL,
                    mcp_tool_name TEXT NOT NULL,
                    mcp_arguments_json TEXT NOT NULL,
                    request_state TEXT NOT NULL,
                    request_key TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    prompt_message TEXT NOT NULL,
                    choices_json TEXT NOT NULL,
                    is_mutating INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    selected_choice TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_google_mcp_approvals_origin ON google_mcp_approvals(origin_trace_id);
                CREATE INDEX IF NOT EXISTS idx_google_mcp_approvals_status ON google_mcp_approvals(status);
                """
            )

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["mcp_arguments"] = json.loads(item["mcp_arguments_json"])
        item["choices"] = json.loads(item["choices_json"])
        item["is_mutating"] = bool(item["is_mutating"])
        return item

    def create(
        self,
        *,
        service: str,
        channel: str,
        authorized_user_id: int,
        talos_tool_name: str,
        mcp_tool_name: str,
        mcp_arguments: dict[str, Any],
        request_state: str,
        request_key: str,
        field_name: str,
        prompt_message: str,
        choices: list[dict[str, str]],
        is_mutating: bool,
        origin_trace_id: str | None = None,
        ttl_minutes: int = 15,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        approval_id = uuid.uuid4().hex[:12]
        created_dt = (now or datetime.now().astimezone()).astimezone()
        expires_dt = created_dt + timedelta(minutes=ttl_minutes)
        created_at = created_dt.isoformat(timespec="seconds")
        expires_at = expires_dt.isoformat(timespec="seconds")
        trace_id = origin_trace_id if origin_trace_id is not None else current_trace_id()
        mcp_args_json = json.dumps(mcp_arguments, ensure_ascii=False)
        choices_json = json.dumps(choices, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO google_mcp_approvals "
                "(approval_id, service, channel, authorized_user_id, origin_trace_id, talos_tool_name, mcp_tool_name, "
                "mcp_arguments_json, request_state, request_key, field_name, prompt_message, choices_json, "
                "is_mutating, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    approval_id,
                    service,
                    channel,
                    authorized_user_id,
                    trace_id,
                    talos_tool_name,
                    mcp_tool_name,
                    mcp_args_json,
                    request_state,
                    request_key,
                    field_name,
                    prompt_message,
                    choices_json,
                    1 if is_mutating else 0,
                    created_at,
                    expires_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        return self._decode(row)

    def get(self, approval_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def list_trace_pending(self, origin_trace_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM google_mcp_approvals "
                "WHERE origin_trace_id = ? AND status = 'pending' AND telegram_message_id IS NULL "
                "ORDER BY created_at ASC",
                (origin_trace_id,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def set_message(
        self,
        approval_id: str,
        *,
        chat_id: int,
        topic_id: int | None,
        telegram_message_id: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE google_mcp_approvals "
                "SET chat_id = ?, topic_id = ?, telegram_message_id = ? "
                "WHERE approval_id = ?",
                (chat_id, topic_id, telegram_message_id, approval_id),
            )

    def claim(
        self,
        approval_id: str,
        *,
        user_id: int,
        selected_choice: str,
        now: datetime | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        now_dt = (now or datetime.now().astimezone()).astimezone()
        now_iso = now_dt.isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                return (False, "not_found", None)
            if int(row["authorized_user_id"]) != user_id:
                return (False, "unauthorized", None)
            if row["status"] != "pending":
                return (False, str(row["status"]), self._decode(row))
            expires_dt = datetime.fromisoformat(row["expires_at"])
            if now_dt >= expires_dt:
                conn.execute(
                    "UPDATE google_mcp_approvals SET status = 'expired', resolved_at = ? "
                    "WHERE approval_id = ? AND status = 'pending'",
                    (now_iso, approval_id),
                )
                updated = conn.execute(
                    "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                return (False, str(updated["status"]), self._decode(updated))
            cur = conn.execute(
                "UPDATE google_mcp_approvals SET status = 'in_flight', selected_choice = ?, resolved_at = ? "
                "WHERE approval_id = ? AND status = 'pending'",
                (selected_choice, now_iso, approval_id),
            )
            updated = conn.execute(
                "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        return (cur.rowcount == 1, str(updated["status"]), self._decode(updated))

    def resolve(
        self,
        approval_id: str,
        status: str,
        *,
        now: datetime | None = None,
    ) -> None:
        now_iso = (now or datetime.now().astimezone()).astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE google_mcp_approvals SET status = ?, resolved_at = ? WHERE approval_id = ?",
                (status, now_iso, approval_id),
            )

    def recover_in_flight(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        now_iso = (now or datetime.now().astimezone()).astimezone().isoformat(timespec="seconds")
        recovered: list[dict[str, Any]] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM google_mcp_approvals WHERE status = 'in_flight' ORDER BY created_at ASC"
            ).fetchall()
            for row in rows:
                new_status = "uncertain" if bool(row["is_mutating"]) else "failed"
                conn.execute(
                    "UPDATE google_mcp_approvals SET status = ?, resolved_at = ? "
                    "WHERE approval_id = ? AND status = 'in_flight'",
                    (new_status, now_iso, row["approval_id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM google_mcp_approvals WHERE approval_id = ?",
                    (row["approval_id"],),
                ).fetchone()
                recovered.append(self._decode(updated))
        return recovered
