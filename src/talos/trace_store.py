"""Trace, event, model-call, and tool-log persistence mixin for ConversationStore."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .tracing import TraceEvent, current_trace

logger = logging.getLogger(__name__)


class TraceStoreMixin:
    _connect: Callable[[], contextlib.AbstractContextManager[sqlite3.Connection]]

    def log_tool_call(
        self,
        channel: str,
        tool_name: str,
        args_json: str,
        result_preview: str,
        *,
        trace_id: str | None = None,
        is_error: bool = False,
        duration_ms: float | None = None,
    ) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        state = current_trace()
        active_trace = trace_id if trace_id is not None else (state.trace_id if state else None)
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        channel,
                        tool_name,
                        args_json,
                        result_preview,
                        ts,
                        active_trace,
                        1 if is_error else 0,
                        round(duration_ms, 2) if duration_ms is not None else None,
                    ),
                )
        except sqlite3.Error as exc:
            logger.warning("Failed to log tool call for %s/%s: %s", channel, tool_name, exc)

    def log_model_call(
        self,
        channel: str,
        backend: str,
        model: str,
        purpose: str,
        request_data: dict[str, Any],
        response_text: str,
        status: str,
        duration_seconds: float,
        *,
        trace_id: str | None = None,
    ) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        state = current_trace()
        active_trace = trace_id if trace_id is not None else (state.trace_id if state else None)
        req_json = json.dumps(request_data, ensure_ascii=False, default=str)
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO model_calls (channel, backend, model, purpose, request_json, response_text, status, duration_seconds, created_at, trace_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        channel,
                        backend,
                        model,
                        purpose,
                        req_json,
                        response_text,
                        status,
                        round(duration_seconds, 3),
                        ts,
                        active_trace,
                    ),
                )
        except sqlite3.Error as exc:
            logger.warning("Failed to log model call for %s/%s: %s", channel, backend, exc)

    def start_trace(
        self,
        trace_id: str,
        channel: str,
        kind: str,
        backend: str,
        model: str,
    ) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        now_epoch = time.time()
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO traces "
                    "(trace_id, channel, kind, backend, model, status, error_summary, duration_seconds, session_path, created_at, created_ts) "
                    "VALUES (?, ?, ?, ?, ?, 'running', '', 0.0, '', ?, ?)",
                    (trace_id, channel, kind, backend, model, ts, now_epoch),
                )
        except sqlite3.Error as exc:
            logger.warning("Failed to start trace %s: %s", trace_id, exc)

    def finish_trace(
        self,
        trace_id: str,
        status: str,
        duration_seconds: float,
        *,
        error_summary: str = "",
        session_path: str = "",
    ) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE traces SET status = ?, duration_seconds = ?, error_summary = ?, "
                    "session_path = COALESCE(NULLIF(?, ''), session_path) WHERE trace_id = ?",
                    (status, round(duration_seconds, 3), error_summary, session_path, trace_id),
                )
        except sqlite3.Error as exc:
            logger.warning("Failed to finish trace %s: %s", trace_id, exc)

    def log_trace_events(
        self,
        trace_id: str,
        events: Sequence[TraceEvent],
    ) -> None:
        if not events:
            return
        default_ts = datetime.now().astimezone().isoformat(timespec="seconds")
        rows = [
            (
                trace_id,
                event[0],
                event[1],
                json.dumps(event[2], ensure_ascii=False, default=str),
                event[3] if len(event) == 4 else default_ts,
            )
            for event in events
        ]
        try:
            with self._connect() as conn:
                conn.executemany(
                    "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
        except sqlite3.Error as exc:
            logger.warning("Failed to log trace events for %s: %s", trace_id, exc)

    def list_traces(
        self,
        *,
        channel: str | None = None,
        status: str | None = None,
        backend: str | None = None,
        since_ts: float | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if backend:
            clauses.append("backend = ?")
            params.append(backend)
        if since_ts is not None:
            clauses.append("created_ts >= ?")
            params.append(since_ts)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            f"SELECT trace_id, channel, kind, backend, model, status, error_summary, duration_seconds, session_path, created_at "
            f"FROM traces {where} ORDER BY created_ts DESC LIMIT ?"
        )
        params.append(limit)
        try:
            with self._connect() as conn:
                return [dict(row) for row in conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            return []

    def get_trace_summary(self, trace_id: str) -> dict[str, Any] | None:
        """Read bounded trace metadata without loading prompts, results, or event payloads."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT trace_id, channel, kind, status, duration_seconds, created_at, "
                "CASE WHEN error_summary = '' THEN 0 ELSE 1 END AS has_error FROM traces WHERE trace_id = ?",
                (trace_id,),
            ).fetchone()
            if row is None:
                return None
            trace = dict(row)
            events = [
                dict(r)
                for r in conn.execute(
                    "SELECT seq, kind FROM trace_events WHERE trace_id = ? ORDER BY seq, id LIMIT 40", (trace_id,)
                )
            ]
            models = [
                dict(r)
                for r in conn.execute(
                    "SELECT duration_seconds FROM model_calls WHERE trace_id = ? ORDER BY id LIMIT 20", (trace_id,)
                )
            ]
            tools = [
                dict(r)
                for r in conn.execute(
                    "SELECT tool_name, is_error FROM tool_logs WHERE trace_id = ? ORDER BY id LIMIT 20", (trace_id,)
                )
            ]
            counts = {
                name: conn.execute(f"SELECT count(*) FROM {table} WHERE trace_id = ?", (trace_id,)).fetchone()[0]
                for name, table in (
                    ("events", "trace_events"),
                    ("model_calls", "model_calls"),
                    ("tool_logs", "tool_logs"),
                )
            }
        return {"trace": trace, "events": events, "model_calls": models, "tool_logs": tools, "counts": counts}

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as conn:
                trace_row = conn.execute(
                    "SELECT trace_id, channel, kind, backend, model, status, error_summary, duration_seconds, session_path, created_at "
                    "FROM traces WHERE trace_id = ?",
                    (trace_id,),
                ).fetchone()
                if trace_row is None:
                    return None
                model_calls = [
                    {
                        **dict(row),
                        "request": json.loads(row["request_json"]),
                    }
                    for row in conn.execute(
                        "SELECT id, channel, backend, model, purpose, request_json, response_text, status, duration_seconds, created_at "
                        "FROM model_calls WHERE trace_id = ? ORDER BY id",
                        (trace_id,),
                    ).fetchall()
                ]
                events = [
                    {
                        "id": row["id"],
                        "seq": row["seq"],
                        "kind": row["kind"],
                        "payload": json.loads(row["payload_json"]),
                        "created_at": row["created_at"],
                    }
                    for row in conn.execute(
                        "SELECT id, seq, kind, payload_json, created_at FROM trace_events WHERE trace_id = ? ORDER BY seq, id",
                        (trace_id,),
                    ).fetchall()
                ]
                tool_logs = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT id, channel, tool_name, args_json, result_preview, is_error, duration_ms, created_at "
                        "FROM tool_logs WHERE trace_id = ? ORDER BY id",
                        (trace_id,),
                    ).fetchall()
                ]
            return {"trace": dict(trace_row), "model_calls": model_calls, "events": events, "tool_logs": tool_logs}
        except sqlite3.OperationalError:
            return None

    def prune_traces(
        self,
        days: int,
        *,
        dry_run: bool = False,
        session_dir: Path | None = None,
    ) -> dict[str, int]:
        counts = {"traces": 0, "trace_events": 0, "model_calls": 0, "tool_logs": 0, "session_files": 0}
        if days <= 0:
            return counts
        cutoff_ts = time.time() - (days * 86400)
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS c FROM traces WHERE created_ts < ?", (cutoff_ts,)).fetchone()
                counts["traces"] = int(row["c"]) if row else 0
                if counts["traces"]:
                    subq = "SELECT trace_id FROM traces WHERE created_ts < ?"
                    for table in ("trace_events", "model_calls", "tool_logs"):
                        trow = conn.execute(
                            f"SELECT COUNT(*) AS c FROM {table} WHERE trace_id IN ({subq})", (cutoff_ts,)
                        ).fetchone()
                        counts[table] = int(trow["c"]) if trow else 0
                    if not dry_run:
                        for table in ("trace_events", "model_calls", "tool_logs"):
                            conn.execute(f"DELETE FROM {table} WHERE trace_id IN ({subq})", (cutoff_ts,))
                        conn.execute("DELETE FROM traces WHERE created_ts < ?", (cutoff_ts,))
        except sqlite3.OperationalError:
            return counts
        if session_dir is not None and session_dir.is_dir():
            for path in session_dir.glob("*.jsonl"):
                try:
                    if path.stat().st_mtime < cutoff_ts:
                        counts["session_files"] += 1
                        if not dry_run:
                            path.unlink(missing_ok=True)
                except OSError:
                    continue
        return counts
