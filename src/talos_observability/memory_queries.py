"""Read-only Markdown memory and dream-state inspection queries for Talos observability."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .db import (
    _TRACE_SUMMARY_COLS,
    InvalidParameterError,
    _channel_epoch_stats,
    _connect_ro,
    _has_cols,
    _table_columns,
)

MAX_FILE_BYTES = 65536
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TOPIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")


@dataclass(frozen=True, slots=True)
class MemoryBudgets:
    global_max_lines: int = 100
    global_max_chars: int = 4000
    channel_max_lines: int = 100
    channel_max_chars: int = 4000


DEFAULT_BUDGETS = MemoryBudgets()


class MemoryUnavailableError(RuntimeError):
    """Raised when the memory directory is unconfigured or unavailable on disk."""


class MemoryFileNotFoundError(FileNotFoundError):
    """Raised when a valid requested memory file does not exist."""


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def _scan_scope_files(
    root: Path,
    index_path: Path,
    topics_dir: Path,
    *,
    max_lines: int,
    max_chars: int,
) -> tuple[dict[str, Any], float | None]:
    index_exists = False
    lines = 0
    chars = 0
    modified_at: str | None = None
    mtime: float | None = None

    resolved_index = index_path.resolve()
    if resolved_index.is_relative_to(root) and resolved_index.is_file():
        index_exists = True
        text = resolved_index.read_text(encoding="utf-8", errors="replace")
        lines = len(text.splitlines())
        chars = len(text)
        mtime = resolved_index.stat().st_mtime
        modified_at = datetime.fromtimestamp(mtime, tz=UTC).isoformat(timespec="seconds")

    topics: list[str] = []
    if topics_dir.is_dir():
        for entry in sorted(topics_dir.iterdir(), key=lambda p: p.name):
            if _TOPIC_RE.match(entry.name):
                resolved = entry.resolve()
                if resolved.is_relative_to(root) and resolved.is_file():
                    topics.append(entry.name)

    info = {
        "index_exists": index_exists,
        "lines": lines,
        "chars": chars,
        "max_lines": max_lines,
        "max_chars": max_chars,
        "line_pct": round((lines / max_lines) * 100, 1) if max_lines > 0 else 0.0,
        "char_pct": round((chars / max_chars) * 100, 1) if max_chars > 0 else 0.0,
        "modified_at": modified_at,
        "topics": topics,
    }
    return info, mtime


def _parse_iso_ts(value: str) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _discover_memory_channels(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    dream_states: dict[str, dict[str, Any]],
    mem_root: Path | None,
    fs_available: bool,
) -> set[str]:
    channels: set[str] = set()
    for scope in dream_states:
        if scope.startswith("channel:"):
            ch = scope[len("channel:") :]
            if ch:
                channels.add(ch)
    if _has_cols(schema, "traces", "channel"):
        for r in conn.execute("SELECT DISTINCT channel FROM traces WHERE channel != 'global'").fetchall():
            channels.add(str(r["channel"]))
    if _has_cols(schema, "messages", "id", "channel"):
        for r in conn.execute("SELECT DISTINCT channel FROM messages").fetchall():
            channels.add(str(r["channel"]))
    if fs_available and mem_root is not None:
        ch_dir = mem_root / "channels"
        if ch_dir.is_dir():
            for entry in ch_dir.iterdir():
                if entry.is_file() and _TOPIC_RE.match(entry.name):
                    channels.add(entry.stem)
                elif entry.is_dir() and _CHANNEL_RE.match(entry.name):
                    channels.add(entry.name)
    return channels


def _compute_global_pending(
    fs_available: bool,
    global_state: dict[str, Any],
    channel_mtimes: list[float],
) -> bool | None:
    if not fs_available:
        return None
    if not channel_mtimes:
        return False
    last_global_ts = _parse_iso_ts(str(global_state.get("last_dream_at", "")))
    if last_global_ts is None:
        return True
    return max(channel_mtimes) > last_global_ts


def get_memory_overview(
    db_path: Path | str,
    *,
    memory_dir: Path | str | None = None,
    budgets: MemoryBudgets = DEFAULT_BUDGETS,
) -> dict[str, Any]:
    mem_root = Path(memory_dir).expanduser().resolve() if memory_dir else None
    fs_available = mem_root is not None and mem_root.is_dir()

    with _connect_ro(db_path) as conn:
        schema = _table_columns(conn)
        epoch_stats = _channel_epoch_stats(conn, schema)

        dream_states: dict[str, dict[str, Any]] = {}
        if _has_cols(
            schema,
            "memory_dream_state",
            "scope",
            "last_message_id",
            "last_input_hash",
            "last_dream_at",
            "last_status",
            "last_error",
        ):
            for r in conn.execute("SELECT * FROM memory_dream_state").fetchall():
                dream_states[str(r["scope"])] = dict(r)

        channels = _discover_memory_channels(conn, schema, dream_states, mem_root, fs_available)
        has_messages = _has_cols(schema, "messages", "id", "channel")

        backlogs: dict[str, int | None] = {}
        for ch in sorted(channels):
            if not has_messages:
                backlogs[ch] = None
            else:
                st = dream_states.get(f"channel:{ch}")
                last_id = int(st["last_message_id"]) if st else 0
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE channel = ? AND id > ?",
                    (ch, last_id),
                ).fetchone()
                backlogs[ch] = int(row["c"])

        recent_dream_traces: list[dict[str, Any]] = []
        if _has_cols(schema, "traces", *_TRACE_SUMMARY_COLS):
            recent_dream_traces = [
                dict(r)
                for r in conn.execute(
                    "SELECT trace_id, channel, kind, backend, model, status, error_summary, duration_seconds, created_at "
                    "FROM traces WHERE kind = 'dream' ORDER BY created_ts DESC LIMIT 15"
                ).fetchall()
            ]

        recent_memory_tools: list[dict[str, Any]] = []
        if _has_cols(
            schema,
            "tool_logs",
            "id",
            "channel",
            "tool_name",
            "args_json",
            "result_preview",
            "is_error",
            "duration_ms",
            "created_at",
            "trace_id",
        ):
            for r in conn.execute(
                "SELECT id, channel, tool_name, args_json, result_preview, is_error, duration_ms, created_at, trace_id "
                "FROM tool_logs WHERE tool_name LIKE 'memory_%' ORDER BY id DESC LIMIT 20"
            ).fetchall():
                item = dict(r)
                item["is_error"] = bool(item["is_error"])
                recent_memory_tools.append(item)

    global_state = dream_states.get("global", {})
    global_files: dict[str, Any] | None = None
    if fs_available and mem_root is not None:
        global_files, _ = _scan_scope_files(
            mem_root,
            mem_root / "global.md",
            mem_root / "global",
            max_lines=budgets.global_max_lines,
            max_chars=budgets.global_max_chars,
        )

    channel_mtimes: list[float] = []
    channels_out: list[dict[str, Any]] = []
    for ch in sorted(channels):
        st = dream_states.get(f"channel:{ch}", {})
        ep = epoch_stats.get(ch)
        ch_files: dict[str, Any] | None = None
        if fs_available and mem_root is not None and _CHANNEL_RE.match(ch):
            ch_files, mtime = _scan_scope_files(
                mem_root,
                mem_root / "channels" / f"{ch}.md",
                mem_root / "channels" / ch,
                max_lines=budgets.channel_max_lines,
                max_chars=budgets.channel_max_chars,
            )
            if mtime is not None:
                channel_mtimes.append(mtime)
        channels_out.append(
            {
                "channel": ch,
                "last_message_id": int(st.get("last_message_id", 0)),
                "last_dream_at": str(st.get("last_dream_at", "")),
                "last_status": str(st.get("last_status", "")),
                "last_error": str(st.get("last_error", "")),
                "undreamed_messages": backlogs[ch],
                "epoch": ep["epoch"] if ep is not None else None,
                "active_epoch_messages": ep["active_epoch_messages"] if ep is not None else None,
                "files": ch_files,
            }
        )

    pending_update = _compute_global_pending(fs_available, global_state, channel_mtimes)

    return {
        "filesystem_available": fs_available,
        "budgets": {
            "global_max_lines": budgets.global_max_lines,
            "global_max_chars": budgets.global_max_chars,
            "channel_max_lines": budgets.channel_max_lines,
            "channel_max_chars": budgets.channel_max_chars,
        },
        "global": {
            "last_input_hash": str(global_state.get("last_input_hash", "")),
            "last_dream_at": str(global_state.get("last_dream_at", "")),
            "last_status": str(global_state.get("last_status", "")),
            "last_error": str(global_state.get("last_error", "")),
            "pending_update": pending_update,
            "files": global_files,
        },
        "channels": channels_out,
        "recent_dream_traces": recent_dream_traces,
        "recent_memory_tools": recent_memory_tools,
    }


def read_memory_file(
    memory_dir: Path | str | None,
    *,
    scope: str,
    channel: str | None = None,
    topic: str | None = None,
    max_bytes: int = MAX_FILE_BYTES,
) -> dict[str, Any]:
    if not memory_dir:
        raise MemoryUnavailableError("Memory directory is not configured")
    root = Path(memory_dir).expanduser().resolve()
    if not root.is_dir():
        raise MemoryUnavailableError("Memory directory is not available")

    if scope not in ("global", "channel"):
        raise InvalidParameterError("scope must be 'global' or 'channel'")

    if topic is not None and topic != "" and not _TOPIC_RE.match(topic):
        raise InvalidParameterError(f"Invalid topic filename: {topic!r}")

    if scope == "global":
        if channel:
            raise InvalidParameterError("channel must not be provided for global scope")
        target = (root / "global" / topic) if topic else (root / "global.md")
    else:
        if not channel or not _CHANNEL_RE.match(channel):
            raise InvalidParameterError(f"Invalid channel name: {channel!r}")
        target = (root / "channels" / channel / topic) if topic else (root / "channels" / f"{channel}.md")

    resolved = target.resolve()
    if not resolved.is_relative_to(root):
        raise InvalidParameterError("Path escapes memory directory")
    if not resolved.is_file():
        raise MemoryFileNotFoundError(f"Memory file not found: {target.name}")

    full_text = resolved.read_text(encoding="utf-8", errors="replace")
    content, truncated = _truncate_utf8(full_text, max_bytes)
    return {
        "scope": scope,
        "channel": channel if scope == "channel" else None,
        "topic": topic or None,
        "rel_path": resolved.relative_to(root).as_posix(),
        "content": content,
        "lines": len(full_text.splitlines()),
        "chars": len(full_text),
        "truncated": truncated,
    }
