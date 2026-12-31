"""Shared trace correlation and model telemetry helpers."""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

TraceEvent = tuple[int, str, Any] | tuple[int, str, Any, str]

_NOISY_LOGGERS: tuple[str, ...] = ("httpx", "httpcore", "telegram", "telegram.ext")


@dataclass
class TraceState:
    trace_id: str
    status: str = "completed"
    error_summary: str = ""
    session_path: str = ""
    openai_store: bool = False
    _seq: int = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq


_CURRENT_TRACE: contextvars.ContextVar[TraceState | None] = contextvars.ContextVar("talos_trace_state", default=None)


def current_trace() -> TraceState | None:
    """Return the active TraceState for the current execution context, if any."""
    return _CURRENT_TRACE.get()


def current_trace_id() -> str | None:
    """Return the active trace ID for the current execution context, if any."""
    state = _CURRENT_TRACE.get()
    return state.trace_id if state is not None else None


def seq_counter() -> Callable[[], int]:
    """Return a monotonic sequence generator bound to the active trace if present."""
    state = _CURRENT_TRACE.get()
    local_seq = 0

    def _next() -> int:
        nonlocal local_seq
        if state is not None:
            return state.next_seq()
        local_seq += 1
        return local_seq

    return _next


def record_model_event(events: list[TraceEvent], next_seq: Callable[[], int], kind: str, payload: Any) -> None:
    """Snapshot model requests and responses while preserving structured SDK objects."""

    def json_default(value: Any) -> Any:
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            return dump()
        if hasattr(value, "__dict__"):
            return vars(value)
        return str(value)

    snapshot = json.loads(json.dumps(payload, ensure_ascii=False, default=json_default))
    ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
    events.append((next_seq(), kind, snapshot, ts))


def mark_trace_outcome(status: str, error_summary: str = "", session_path: str = "") -> None:
    """Update the active trace outcome without overwriting a prior error/blocked status with completed."""
    state = _CURRENT_TRACE.get()
    if state is None:
        return
    if status != "completed" or state.status == "completed":
        state.status = status
    if error_summary and not state.error_summary:
        state.error_summary = error_summary
    if session_path:
        state.session_path = session_path


@contextlib.contextmanager
def trace_scope(
    trace_id: str | None,
    *,
    openai_store: bool = False,
) -> Iterator[TraceState | None]:
    """Bind a TraceState for the duration of the block."""
    state = TraceState(trace_id=trace_id, openai_store=openai_store) if trace_id else None
    token = _CURRENT_TRACE.set(state)
    try:
        yield state
    finally:
        _CURRENT_TRACE.reset(token)


def extract_openai_telemetry(response: Any) -> dict[str, Any]:
    """Extract response ID, status/incomplete details, token usage, and reasoning items."""
    telemetry: dict[str, Any] = {}
    resp_id = getattr(response, "id", None)
    if isinstance(resp_id, str) and resp_id:
        telemetry["response_id"] = resp_id
    status = getattr(response, "status", None)
    if isinstance(status, str) and status:
        telemetry["status"] = status
    incomplete = getattr(response, "incomplete_details", None)
    if incomplete is not None:
        reason = getattr(incomplete, "reason", None)
        telemetry["incomplete_details"] = {"reason": reason} if reason is not None else str(incomplete)
    usage = getattr(response, "usage", None)
    if usage is not None:
        usage_dict: dict[str, Any] = {}
        for field_name in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"):
            val = getattr(usage, field_name, None)
            if isinstance(val, int):
                usage_dict[field_name] = val
        in_details = getattr(usage, "input_tokens_details", None)
        if in_details is not None and isinstance(getattr(in_details, "cached_tokens", None), int):
            usage_dict["cached_tokens"] = in_details.cached_tokens
        out_details = getattr(usage, "output_tokens_details", None)
        if out_details is not None and isinstance(getattr(out_details, "reasoning_tokens", None), int):
            usage_dict["reasoning_tokens"] = out_details.reasoning_tokens
        if usage_dict:
            telemetry["usage"] = usage_dict
    output_items = getattr(response, "output", None)
    if isinstance(output_items, list):
        reasoning_summaries: list[str] = []
        for item in output_items:
            if getattr(item, "type", None) != "reasoning":
                continue
            for part in getattr(item, "summary", None) or []:
                text = getattr(part, "text", None)
                if isinstance(text, str) and text.strip():
                    reasoning_summaries.append(text.strip())
        if reasoning_summaries:
            telemetry["reasoning_summary"] = "\n".join(reasoning_summaries)
    return telemetry


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        trace_id = current_trace_id()
        if trace_id is not None:
            payload["trace_id"] = trace_id
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str | None = None, *, stream: Any | None = None) -> None:
    """Configure structured JSON stderr logging with trace_id correlation."""
    raw = (level if level is not None else os.environ.get("TALOS_LOG_LEVEL", "INFO")).strip().upper() or "INFO"
    level_map = logging.getLevelNamesMapping()
    candidate = level_map.get(raw)
    invalid = candidate is None or candidate <= logging.NOTSET
    resolved = logging.INFO if invalid else candidate
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(_JsonLogFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(resolved)
    third_party_level = logging.DEBUG if resolved == logging.DEBUG else logging.WARNING
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(third_party_level)
    if invalid:
        logging.getLogger(__name__).warning("Invalid TALOS_LOG_LEVEL %r; falling back to INFO", raw)
