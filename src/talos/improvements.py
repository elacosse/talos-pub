"""Read-only cross-channel diagnostics and handoff bundle writer for the improvements channel."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .conversation_store import ConversationStore
from .vault import VaultSandbox

IMPROVEMENTS_CHANNEL = "improvements"
IMPROVEMENTS_DIR = "Improvements"
DEFAULT_TRACES_LIMIT = 15
MAX_TRACES_LIMIT = 50
DEFAULT_MESSAGES_LIMIT = 10
MAX_MESSAGES_LIMIT = 30


def _clamp_limit(value: Any, *, default: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("limit must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer") from exc
    return max(1, min(parsed, maximum))


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")
    return slug or "improvement"


def list_recent_traces(
    store: ConversationStore,
    *,
    channel: str | None = None,
    status: str | None = None,
    since_hours: Any = None,
    limit: Any = None,
) -> list[dict[str, Any]]:
    """Return recent execution trace summaries."""
    bounded_limit = _clamp_limit(limit, default=DEFAULT_TRACES_LIMIT, maximum=MAX_TRACES_LIMIT)
    since_ts: float | None = None
    if since_hours is not None:
        if isinstance(since_hours, bool):
            raise ValueError("since_hours must be a positive number")
        try:
            hours = float(since_hours)
        except (TypeError, ValueError) as exc:
            raise ValueError("since_hours must be a positive number") from exc
        if hours <= 0:
            raise ValueError("since_hours must be a positive number")
        since_ts = time.time() - (hours * 3600.0)
    rows = store.list_traces(
        channel=(channel or "").strip() or None,
        status=(status or "").strip() or None,
        since_ts=since_ts,
        limit=bounded_limit,
    )
    return rows


def get_trace_detail(store: ConversationStore, trace_id: str) -> str:
    """Return bounded metadata; full traces remain in the observability dashboard."""
    cleaned = trace_id.strip()
    if not cleaned:
        raise ValueError("trace_id is required")
    detail = store.get_trace_summary(cleaned)
    if detail is None:
        raise ValueError(f"Trace not found: {cleaned}")
    trace = detail["trace"]
    summary = {
        "trace": {
            key: trace.get(key) for key in ("trace_id", "channel", "kind", "status", "duration_seconds", "created_at")
        },
        "has_error": bool(trace.get("has_error")),
        "events": [
            {
                "seq": event.get("seq"),
                "kind": event.get("kind")
                if event.get("kind")
                in {"pi_tool_execution_start", "pi_tool_execution_end", "pi_message_end", "pi_timeout_diagnostics"}
                else "other",
            }
            for event in detail["events"][:40]
        ],
        "model_calls": [{"duration_seconds": call.get("duration_seconds")} for call in detail["model_calls"][:20]],
        "tool_logs": [
            {
                "tool_name": call["tool_name"]
                if call["tool_name"]
                in {
                    "read_file",
                    "write_file",
                    "edit_file",
                    "append_file",
                    "delete_file",
                    "search_vault",
                    "list_files",
                    "search_history",
                    "save_improvement_bundle",
                    "get_trace_detail",
                }
                else "other",
                "is_error": call["is_error"],
            }
            for call in detail["tool_logs"]
        ],
        "omitted": {
            key: max(0, detail["counts"][key] - limit)
            for key, limit in (("events", 40), ("model_calls", 20), ("tool_logs", 20))
        },
        "notice": "Payloads withheld. Inspect the full trace in the observability dashboard.",
    }
    return json.dumps(summary, ensure_ascii=False, default=str)


def get_channel_messages(
    store: ConversationStore,
    channel: str,
    *,
    limit: Any = None,
) -> dict[str, Any]:
    """Return recent messages for any channel."""
    target = channel.strip()
    if not target:
        raise ValueError("channel is required")
    bounded_limit = _clamp_limit(limit, default=DEFAULT_MESSAGES_LIMIT, maximum=MAX_MESSAGES_LIMIT)
    rows = store.get_recent_messages(target, limit=bounded_limit)
    safe_rows = [
        {
            "role": row["role"],
            "content": row["content"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]
    return {"channel": target, "redacted": False, "messages": safe_rows}


def _format_trace_section(trace_id: str, detail: dict[str, Any] | None) -> str:
    if detail is None:
        return f"### Trace `{trace_id}`\n\n_Trace not found in store._"
    tr = detail["trace"]
    lines = [
        f"### Trace `{tr['trace_id']}`",
        "",
        f"- **Channel:** `{tr['channel']}` ({tr['kind']})",
        f"- **Backend / Model:** `{tr['backend']}` / `{tr['model']}`",
        f"- **Status:** `{tr['status']}` ({float(tr['duration_seconds']):.2f}s)",
        f"- **Created:** `{tr['created_at']}`",
    ]
    if tr.get("error_summary"):
        err = str(tr["error_summary"])
        lines.append(f"- **Error:** {err}")
    if detail["tool_logs"]:
        lines.extend(["", "#### Tool Calls", ""])
        for tl in detail["tool_logs"]:
            flag = " [ERROR]" if tl.get("is_error") else ""
            args_text = str(tl.get("args_json", ""))
            preview = str(tl.get("result_preview", ""))
            lines.append(f"- `{tl['tool_name']}`{flag}: args=`{args_text}` -> {preview}")
    if detail["model_calls"]:
        lines.extend(["", "#### Model Calls", ""])
        for mc in detail["model_calls"]:
            lines.append(
                f"- `{mc['purpose']}` (`{mc['backend']}`/`{mc['model']}`) -> "
                f"`{mc['status']}` ({float(mc['duration_seconds']):.2f}s)"
            )
    if detail["events"]:
        lines.extend(["", "#### Trace Events", ""])
        for ev in detail["events"]:
            payload = json.dumps(ev["payload"], ensure_ascii=False)
            lines.append(f"- `[{ev['seq']}] {ev['kind']}`: `{payload}`")
    return "\n".join(lines)


def _next_bundle_path(sandbox: VaultSandbox, date_prefix: str, slug: str) -> str:
    base = f"{IMPROVEMENTS_DIR}/{date_prefix}-{slug}"
    candidate = f"{base}.md"
    suffix = 2
    while sandbox.resolve_path(candidate, for_write=True).exists():
        candidate = f"{base}-{suffix}.md"
        suffix += 1
    return candidate


def save_improvement_bundle(
    sandbox: VaultSandbox,
    store: ConversationStore,
    *,
    title: str,
    feedback: str,
    target_channel: str = "",
    notes: str = "",
    trace_ids: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write a self-contained Markdown handoff bundle into the vault."""
    cleaned_title = title.strip()
    cleaned_feedback = feedback.strip()
    if not cleaned_title:
        raise ValueError("title is required")
    if not cleaned_feedback:
        raise ValueError("feedback is required")

    ts = now or datetime.now(UTC)
    date_prefix = ts.strftime("%Y-%m-%d")
    slug = _slugify(cleaned_title)
    rel_path = _next_bundle_path(sandbox, date_prefix, slug)
    bundle_id = Path(rel_path).stem

    cleaned_trace_ids: list[str] = []
    for raw_id in trace_ids or []:
        tid = str(raw_id).strip()
        if tid and tid not in cleaned_trace_ids:
            cleaned_trace_ids.append(tid)

    frontmatter = {
        "id": bundle_id,
        "title": cleaned_title,
        "status": "open",
        "created_at": ts.isoformat(),
        "target_channel": target_channel.strip() or None,
        "trace_ids": cleaned_trace_ids,
    }
    fm_yaml = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    sections = [
        f"---\n{fm_yaml}\n---",
        f"# {cleaned_title}",
        f"## Feedback\n\n{cleaned_feedback}",
    ]
    cleaned_notes = notes.strip()
    if cleaned_notes:
        sections.append(f"## Context & Observations\n\n{cleaned_notes}")
    if cleaned_trace_ids:
        trace_blocks = [_format_trace_section(tid, store.get_trace(tid)) for tid in cleaned_trace_ids]
        sections.append("## Correlated Traces\n\n" + "\n\n".join(trace_blocks))

    saved = sandbox.write_file(rel_path, "\n\n".join(sections) + "\n")
    return {"id": bundle_id, "path": saved, "trace_ids": cleaned_trace_ids}
