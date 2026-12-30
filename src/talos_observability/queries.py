"""Schema-tolerant read-only SQLite overview and trace queries for Talos observability."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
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

VALID_RANGES: dict[str, int | None] = {
    "1h": 3600,
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "all": None,
}
DEFAULT_STALE_RUNNING_SECONDS = 900
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

_USAGE_KEY_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("input_tokens", ("input_tokens", "prompt_tokens", "input")),
    ("output_tokens", ("output_tokens", "completion_tokens", "output")),
    ("total_tokens", ("total_tokens", "total")),
    ("cached_tokens", ("cached_tokens", "cacheRead")),
    ("reasoning_tokens", ("reasoning_tokens",)),
)


def parse_range_cutoff(range_key: str, *, now_ts: float | None = None) -> float | None:
    if range_key not in VALID_RANGES:
        raise InvalidParameterError(f"Unsupported range: {range_key!r}")
    seconds = VALID_RANGES[range_key]
    if seconds is None:
        return None
    current = now_ts if now_ts is not None else time.time()
    return current - seconds


def _safe_json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _extract_usage(payload: Any) -> dict[str, int]:
    if not isinstance(payload, dict):
        return {}
    candidate = payload.get("usage") if isinstance(payload.get("usage"), dict) else payload
    result: dict[str, int] = {}
    for out_key, aliases in _USAGE_KEY_MAP:
        for alias in aliases:
            val = candidate.get(alias)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                result[out_key] = val
                break
    if "total_tokens" not in result and ("input_tokens" in result or "output_tokens" in result):
        result["total_tokens"] = result.get("input_tokens", 0) + result.get("output_tokens", 0)
    return result


def _empty_tokens() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }


def _add_tokens(target: dict[str, int], delta: dict[str, int]) -> None:
    for key in target:
        target[key] += delta.get(key, 0)


def _aggregate_trace_tokens(events_by_trace: dict[str, list[tuple[str, Any]]]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for trace_id, events in events_by_trace.items():
        step_usages = [_extract_usage(p) for k, p in events if k in ("pi_message_end", "openai_step")]
        step_usages = [u for u in step_usages if u]
        chosen = step_usages
        if not chosen:
            chosen = [_extract_usage(p) for k, p in events if k == "model_response"]
            chosen = [u for u in chosen if u]
        if chosen:
            acc = _empty_tokens()
            for usage in chosen:
                _add_tokens(acc, usage)
            totals[trace_id] = acc
    return totals


def _normalize_error(summary: str) -> str:
    for line in summary.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
    return "(no error summary)"


def _extract_rejected_tool(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("tool_name", "tool", "name"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "unknown"


def _round_rate(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def _avg_duration(durations: list[float]) -> float:
    return round(sum(durations) / len(durations), 3) if durations else 0.0


def _record_rollup(bucket: dict[str, Any], *, is_problem: bool, is_running: bool, duration: float) -> None:
    bucket["runs"] += 1
    if is_problem:
        bucket["problems"] += 1
    if not is_running:
        bucket["durations"].append(duration)


def _fetch_overview_events(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    trace_ids: list[str],
) -> tuple[dict[str, list[tuple[str, Any]]], int, dict[str, int], int]:
    events_by_trace: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    tool_rejected_counts: dict[str, int] = defaultdict(int)
    tool_rejected_total = 0
    timeout_count = 0

    if not trace_ids or not _has_cols(schema, "trace_events", "trace_id", "kind", "payload_json"):
        return events_by_trace, tool_rejected_total, tool_rejected_counts, timeout_count

    placeholders = ",".join("?" for _ in trace_ids)
    ev_rows = conn.execute(
        f"SELECT trace_id, kind, payload_json FROM trace_events "
        f"WHERE trace_id IN ({placeholders}) "
        f"AND kind IN ('pi_message_end', 'openai_step', 'model_response', 'tool_rejected', 'pi_timeout_output')",
        trace_ids,
    ).fetchall()
    for row in ev_rows:
        kind = str(row["kind"])
        payload = _safe_json_loads(row["payload_json"])
        if kind == "tool_rejected":
            tool_rejected_total += 1
            tool_rejected_counts[_extract_rejected_tool(payload)] += 1
        elif kind == "pi_timeout_output":
            timeout_count += 1
        else:
            events_by_trace[str(row["trace_id"])].append((kind, payload))
    return events_by_trace, tool_rejected_total, tool_rejected_counts, timeout_count


def _fetch_tool_summary(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    cutoff: float | None,
) -> list[dict[str, Any]]:
    if not (
        _has_cols(schema, "tool_logs", "tool_name", "trace_id", "is_error", "duration_ms")
        and _has_cols(schema, "traces", "trace_id", "created_ts")
    ):
        return []
    sql = (
        "SELECT tl.tool_name, COUNT(*) AS calls, SUM(CASE WHEN tl.is_error != 0 THEN 1 ELSE 0 END) AS errors, "
        "AVG(tl.duration_ms) AS avg_ms, MAX(tl.duration_ms) AS max_ms "
        "FROM tool_logs tl INNER JOIN traces t ON tl.trace_id = t.trace_id"
    )
    params: list[Any] = []
    if cutoff is not None:
        sql += " WHERE t.created_ts >= ?"
        params.append(cutoff)
    sql += " GROUP BY tl.tool_name ORDER BY errors DESC, calls DESC LIMIT 30"
    summary: list[dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        calls = int(row["calls"])
        errors = int(row["errors"] or 0)
        summary.append(
            {
                "tool_name": str(row["tool_name"]),
                "calls": calls,
                "errors": errors,
                "error_rate": _round_rate(errors, calls),
                "avg_duration_ms": round(float(row["avg_ms"]), 2) if row["avg_ms"] is not None else None,
                "max_duration_ms": round(float(row["max_ms"]), 2) if row["max_ms"] is not None else None,
            }
        )
    return summary


def _summarize_traces(
    traces: list[dict[str, Any]],
    tokens_by_trace: dict[str, dict[str, int]],
    epoch_stats: dict[str, dict[str, int]],
    *,
    current_ts: float,
    stale_running_seconds: int,
) -> dict[str, Any]:
    status_counts: dict[str, int] = defaultdict(int)
    non_running_durations: list[float] = []
    active_running = 0
    stale_running = 0
    problem_runs = 0
    total_tokens = _empty_tokens()

    error_groups_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    channel_acc: dict[str, dict[str, Any]] = {}
    backend_acc: dict[tuple[str, str], dict[str, Any]] = {}
    kind_acc: dict[str, dict[str, Any]] = {}
    recent_problems: list[dict[str, Any]] = []

    for tr in traces:
        tid = str(tr["trace_id"])
        ch = str(tr["channel"])
        kind = str(tr["kind"])
        backend = str(tr["backend"])
        model = str(tr["model"])
        status = str(tr["status"])
        dur = float(tr["duration_seconds"] or 0.0)
        created_at = str(tr["created_at"])
        created_ts = float(tr["created_ts"] or 0.0)
        err_summary = str(tr["error_summary"] or "")

        status_counts[status] += 1
        is_running = status == "running"
        is_problem = status not in ("completed", "running")

        if is_running:
            if (current_ts - created_ts) > stale_running_seconds:
                stale_running += 1
            else:
                active_running += 1
        else:
            non_running_durations.append(dur)

        if is_problem:
            problem_runs += 1
            if len(recent_problems) < 15:
                recent_problems.append(
                    {
                        "trace_id": tid,
                        "channel": ch,
                        "kind": kind,
                        "backend": backend,
                        "model": model,
                        "status": status,
                        "error_summary": err_summary,
                        "duration_seconds": dur,
                        "created_at": created_at,
                    }
                )
            norm_err = _normalize_error(err_summary)
            gkey = (status, ch, norm_err)
            if gkey not in error_groups_map:
                error_groups_map[gkey] = {
                    "status": status,
                    "channel": ch,
                    "error_summary": norm_err,
                    "count": 0,
                    "last_seen": created_at,
                    "sample_trace_id": tid,
                }
            error_groups_map[gkey]["count"] += 1

        trace_tok = tokens_by_trace.get(tid)
        if trace_tok:
            _add_tokens(total_tokens, trace_tok)

        ch_entry = channel_acc.setdefault(ch, {"runs": 0, "problems": 0, "durations": [], "last_run_at": created_at})
        _record_rollup(ch_entry, is_problem=is_problem, is_running=is_running, duration=dur)

        b_entry = backend_acc.setdefault(
            (backend, model), {"runs": 0, "problems": 0, "durations": [], "total_tokens": 0}
        )
        _record_rollup(b_entry, is_problem=is_problem, is_running=is_running, duration=dur)
        if trace_tok:
            b_entry["total_tokens"] += trace_tok["total_tokens"]

        k_entry = kind_acc.setdefault(kind, {"runs": 0, "problems": 0, "durations": []})
        _record_rollup(k_entry, is_problem=is_problem, is_running=is_running, duration=dur)

    total_runs = len(traces)
    error_groups = sorted(error_groups_map.values(), key=lambda g: (-int(g["count"]), str(g["last_seen"])))[:20]

    channels_out = []
    for ch in sorted(channel_acc):
        entry = channel_acc[ch]
        ep = epoch_stats.get(ch)
        channels_out.append(
            {
                "channel": ch,
                "runs": entry["runs"],
                "problems": entry["problems"],
                "problem_rate": _round_rate(entry["problems"], entry["runs"]),
                "avg_duration_seconds": _avg_duration(entry["durations"]),
                "last_run_at": entry["last_run_at"],
                "epoch": ep["epoch"] if ep is not None else None,
                "active_epoch_messages": ep["active_epoch_messages"] if ep is not None else None,
            }
        )

    backends_out = [
        {
            "backend": backend,
            "model": model,
            "runs": entry["runs"],
            "problems": entry["problems"],
            "problem_rate": _round_rate(entry["problems"], entry["runs"]),
            "avg_duration_seconds": _avg_duration(entry["durations"]),
            "total_tokens": entry["total_tokens"],
        }
        for (backend, model), entry in sorted(backend_acc.items(), key=lambda item: (-item[1]["runs"], item[0]))
    ]

    kinds_out = [
        {
            "kind": kind,
            "runs": entry["runs"],
            "problems": entry["problems"],
            "problem_rate": _round_rate(entry["problems"], entry["runs"]),
            "avg_duration_seconds": _avg_duration(entry["durations"]),
        }
        for kind, entry in sorted(kind_acc.items(), key=lambda item: (-item[1]["runs"], item[0]))
    ]

    return {
        "kpis": {
            "total_runs": total_runs,
            "completed_runs": status_counts.get("completed", 0),
            "problem_runs": problem_runs,
            "problem_rate": _round_rate(problem_runs, total_runs),
            "avg_duration_seconds": _avg_duration(non_running_durations),
            "active_running": active_running,
            "stale_running": stale_running,
            "tokens": total_tokens,
        },
        "status_counts": dict(sorted(status_counts.items())),
        "error_groups": error_groups,
        "channels": channels_out,
        "backends": backends_out,
        "kinds": kinds_out,
        "recent_problems": recent_problems,
    }


def _fetch_health_ingestion(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    cutoff: float | None,
) -> dict[str, Any] | None:
    if not _has_cols(schema, "health_batches", "imported_at", "metric"):
        return None
    row = conn.execute(
        "SELECT COUNT(*) AS total_batches, MAX(imported_at) AS latest_imported_at, "
        "COUNT(DISTINCT metric) AS metrics_count FROM health_batches"
    ).fetchone()
    total_batches = int(row["total_batches"])
    if cutoff is None:
        batches_in_range = total_batches
    else:
        batches_in_range = int(
            conn.execute(
                "SELECT COUNT(*) FROM health_batches WHERE CAST(strftime('%s', imported_at) AS REAL) >= ?",
                (cutoff,),
            ).fetchone()[0]
        )
    return {
        "total_batches": total_batches,
        "batches_in_range": batches_in_range,
        "latest_imported_at": row["latest_imported_at"],
        "metrics_count": int(row["metrics_count"]),
    }


def _fetch_pending_paper_jobs(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
) -> list[dict[str, Any]]:
    if not _has_cols(schema, "paper_jobs", "id", "channel", "identity", "stage"):
        return []
    lease_expr = "lease_owner" if _has_cols(schema, "paper_jobs", "lease_owner") else "NULL AS lease_owner"
    rows = conn.execute(
        f"SELECT id, channel, identity, stage, {lease_expr} "
        "FROM paper_jobs WHERE stage != 'complete' ORDER BY rowid DESC LIMIT 25"
    ).fetchall()
    return [dict(row) for row in rows]


def _fetch_dream_alert_rows(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
) -> list[dict[str, Any]]:
    if not _has_cols(schema, "memory_dream_state", "scope", "last_status", "last_error"):
        return []
    has_blocked = _has_cols(schema, "memory_dream_state", "blocked_message_id")
    blocked_expr = "blocked_message_id" if has_blocked else "0 AS blocked_message_id"
    rows = conn.execute(
        f"SELECT scope, last_status, last_error, {blocked_expr} FROM memory_dream_state ORDER BY scope"
    ).fetchall()
    return [dict(row) for row in rows]


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _alert(severity: str, code: str, title: str, detail: str) -> dict[str, str]:
    return {"severity": severity, "code": code, "title": title, "detail": detail}


def _build_overview_alerts(
    *,
    dream_rows: list[dict[str, Any]],
    poll_rows: list[dict[str, Any]],
    health_ingestion: dict[str, Any] | None,
    stale_running: int,
    inference: dict[str, Any] | None,
    current_ts: float,
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    if inference is not None and inference.get("state") != "ok":
        alerts.append(
            _alert(
                "page",
                "inference_unhealthy",
                "Inference server unhealthy",
                str(inference.get("error") or "Health check failed"),
            )
        )
    if stale_running > 0:
        alerts.append(
            _alert(
                "page",
                "stale_running_traces",
                f"{stale_running} stale running trace(s)",
                "One or more traces exceeded the running staleness threshold.",
            )
        )
    for row in dream_rows:
        status = str(row["last_status"] or "")
        blocked_id = int(row["blocked_message_id"] or 0)
        if status in ("error", "conflict") or blocked_id > 0:
            label = status if status in ("error", "conflict") else "blocked"
            alerts.append(
                _alert(
                    "ticket",
                    "dream_error",
                    f"Memory dream {label} ({row['scope']})",
                    str(row["last_error"] or f"Blocked at message {blocked_id}"),
                )
            )
    for row in poll_rows:
        if str(row["state"]) not in ("healthy", "running"):
            alerts.append(
                _alert(
                    "ticket",
                    "poller_unhealthy",
                    f"Poller {row['integration']} is {row['state']}",
                    str(row.get("error_category") or f"Last attempt: {row.get('last_attempt') or 'never'}"),
                )
            )
    if health_ingestion is not None and int(health_ingestion["total_batches"]) > 0:
        latest_ts = _parse_iso_ts(health_ingestion.get("latest_imported_at"))
        if latest_ts is not None and (current_ts - latest_ts) > 86400:
            alerts.append(
                _alert(
                    "ticket",
                    "health_stale",
                    "Health ingestion stale",
                    f"Latest batch imported at {health_ingestion['latest_imported_at']}",
                )
            )
    return alerts


def get_overview(
    db_path: Path | str,
    *,
    range_key: str = "24h",
    stale_running_seconds: int = DEFAULT_STALE_RUNNING_SECONDS,
    now_ts: float | None = None,
    inference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current_ts = now_ts if now_ts is not None else time.time()
    cutoff = parse_range_cutoff(range_key, now_ts=current_ts)

    with _connect_ro(db_path) as conn:
        schema = _table_columns(conn)
        epoch_stats = _channel_epoch_stats(conn, schema)

        traces: list[dict[str, Any]] = []
        if _has_cols(schema, "traces", *_TRACE_SUMMARY_COLS):
            sql = f"SELECT {', '.join(_TRACE_SUMMARY_COLS)} FROM traces"
            params: list[Any] = []
            if cutoff is not None:
                sql += " WHERE created_ts >= ?"
                params.append(cutoff)
            sql += " ORDER BY created_ts DESC"
            traces = [dict(r) for r in conn.execute(sql, params).fetchall()]

        events_by_trace, tool_rejected_total, tool_rejected_counts, timeout_count = _fetch_overview_events(
            conn, schema, [str(t["trace_id"]) for t in traces]
        )
        tokens_by_trace = _aggregate_trace_tokens(events_by_trace)
        tools_summary = _fetch_tool_summary(conn, schema, cutoff)
        poll_rows: list[dict[str, Any]] = []
        if _has_cols(schema, "poll_status", "integration", "state"):
            poll_rows = [
                dict(row)
                for row in conn.execute("SELECT * FROM poll_status WHERE integration != 'health' ORDER BY integration")
            ]
        health_ingestion = _fetch_health_ingestion(conn, schema, cutoff)
        paper_jobs = _fetch_pending_paper_jobs(conn, schema)
        dream_rows = _fetch_dream_alert_rows(conn, schema)

    summary = _summarize_traces(
        traces,
        tokens_by_trace,
        epoch_stats,
        current_ts=current_ts,
        stale_running_seconds=stale_running_seconds,
    )
    status_counts = summary["status_counts"]
    rejected_tools = [
        {"tool_name": name, "count": count}
        for name, count in sorted(tool_rejected_counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    alerts = _build_overview_alerts(
        dream_rows=dream_rows,
        poll_rows=poll_rows,
        health_ingestion=health_ingestion,
        stale_running=int(summary["kpis"]["stale_running"]),
        inference=inference,
        current_ts=current_ts,
    )
    return {
        "range": range_key,
        **summary,
        "friction": {
            "tool_rejected_count": tool_rejected_total,
            "rejected_tools": rejected_tools,
            "timeout_count": timeout_count,
            "step_limit_count": status_counts.get("step_limit", 0),
            "blocked_count": status_counts.get("blocked", 0),
            "conflict_count": status_counts.get("conflict", 0),
        },
        "tools": tools_summary,
        "poll_status": poll_rows,
        "health_ingestion": health_ingestion,
        "paper_jobs": paper_jobs,
        "inference": inference,
        "alerts": alerts,
    }


def list_traces(
    db_path: Path | str,
    *,
    range_key: str = "24h",
    channel: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    backend: str | None = None,
    problems_only: bool = False,
    q: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now_ts: float | None = None,
) -> dict[str, Any]:
    cutoff = parse_range_cutoff(range_key, now_ts=now_ts)
    if limit < 1 or limit > MAX_LIMIT:
        raise InvalidParameterError(f"limit must be between 1 and {MAX_LIMIT}")

    with _connect_ro(db_path) as conn:
        schema = _table_columns(conn)
        if not _has_cols(schema, "traces", *_TRACE_SUMMARY_COLS):
            return {
                "traces": [],
                "filters": {"channels": [], "kinds": [], "statuses": [], "backends": []},
            }

        has_tool_logs = _has_cols(schema, "tool_logs", "trace_id", "tool_name", "is_error")
        has_events = _has_cols(schema, "trace_events", "trace_id", "kind", "payload_json")

        clauses: list[str] = []
        params: list[Any] = []
        if cutoff is not None:
            clauses.append("t.created_ts >= ?")
            params.append(cutoff)
        if channel:
            clauses.append("t.channel = ?")
            params.append(channel)
        if kind:
            clauses.append("t.kind = ?")
            params.append(kind)
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if backend:
            clauses.append("t.backend = ?")
            params.append(backend)
        if problems_only:
            prob_parts = ["t.status NOT IN ('completed', 'running')"]
            if has_tool_logs:
                prob_parts.append(
                    "EXISTS (SELECT 1 FROM tool_logs tl WHERE tl.trace_id = t.trace_id AND tl.is_error != 0)"
                )
            if has_events:
                prob_parts.append(
                    "EXISTS (SELECT 1 FROM trace_events ev WHERE ev.trace_id = t.trace_id "
                    "AND ev.kind IN ('tool_rejected', 'pi_timeout_output', 'error'))"
                )
            clauses.append("(" + " OR ".join(prob_parts) + ")")
        if q and q.strip():
            like_val = f"%{q.strip()}%"
            q_parts = ["t.trace_id LIKE ?", "t.error_summary LIKE ?"]
            params.extend([like_val, like_val])
            if has_tool_logs:
                q_parts.append(
                    "EXISTS (SELECT 1 FROM tool_logs tl WHERE tl.trace_id = t.trace_id AND tl.tool_name LIKE ?)"
                )
                params.append(like_val)
            if has_events:
                q_parts.append(
                    "EXISTS (SELECT 1 FROM trace_events ev WHERE ev.trace_id = t.trace_id AND ev.payload_json LIKE ?)"
                )
                params.append(like_val)
            clauses.append("(" + " OR ".join(q_parts) + ")")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT t.trace_id, t.channel, t.kind, t.backend, t.model, t.status, "
            f"t.error_summary, t.duration_seconds, t.created_at FROM traces t {where} "
            "ORDER BY t.created_ts DESC LIMIT ?"
        )
        params.append(limit)
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        tids = [str(r["trace_id"]) for r in rows]
        tool_err_counts: dict[str, int] = {}
        rejected_counts: dict[str, int] = {}
        if tids:
            placeholders = ",".join("?" for _ in tids)
            if has_tool_logs:
                for r in conn.execute(
                    f"SELECT trace_id, COUNT(*) AS c FROM tool_logs "
                    f"WHERE trace_id IN ({placeholders}) AND is_error != 0 GROUP BY trace_id",
                    tids,
                ).fetchall():
                    tool_err_counts[str(r["trace_id"])] = int(r["c"])
            if has_events:
                for r in conn.execute(
                    f"SELECT trace_id, COUNT(*) AS c FROM trace_events "
                    f"WHERE trace_id IN ({placeholders}) AND kind = 'tool_rejected' GROUP BY trace_id",
                    tids,
                ).fetchall():
                    rejected_counts[str(r["trace_id"])] = int(r["c"])

        for row in rows:
            tid = str(row["trace_id"])
            row["tool_error_count"] = tool_err_counts.get(tid, 0)
            row["tool_rejected_count"] = rejected_counts.get(tid, 0)

        filters = {
            "channels": [
                str(r[0]) for r in conn.execute("SELECT DISTINCT channel FROM traces ORDER BY channel").fetchall()
            ],
            "kinds": [str(r[0]) for r in conn.execute("SELECT DISTINCT kind FROM traces ORDER BY kind").fetchall()],
            "statuses": [
                str(r[0]) for r in conn.execute("SELECT DISTINCT status FROM traces ORDER BY status").fetchall()
            ],
            "backends": [
                str(r[0]) for r in conn.execute("SELECT DISTINCT backend FROM traces ORDER BY backend").fetchall()
            ],
        }
        return {"traces": rows, "filters": filters}


def _trace_events(conn: sqlite3.Connection, trace_id: str, condition: str = "") -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, seq, kind, payload_json, created_at FROM trace_events "
        f"WHERE trace_id = ? {condition} ORDER BY seq, id",
        (trace_id,),
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "seq": int(row["seq"]),
            "kind": str(row["kind"]),
            "payload": _safe_json_loads(row["payload_json"]),
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]


def get_raw_trace_events(db_path: Path | str, trace_id: str) -> dict[str, Any] | None:
    with _connect_ro(db_path) as conn:
        schema = _table_columns(conn)
        if (
            not _has_cols(schema, "traces", "trace_id")
            or conn.execute("SELECT 1 FROM traces WHERE trace_id = ?", (trace_id,)).fetchone() is None
        ):
            return None
        events = []
        if _has_cols(schema, "trace_events", "id", "trace_id", "seq", "kind", "payload_json", "created_at"):
            events = _trace_events(conn, trace_id, "AND kind IN ('pi_raw_event', 'pi_stdout')")
        return {"events": events}


def get_trace_detail(db_path: Path | str, trace_id: str, *, include_raw: bool = True) -> dict[str, Any] | None:
    with _connect_ro(db_path) as conn:
        schema = _table_columns(conn)
        if not _has_cols(schema, "traces", "trace_id"):
            return None
        row = conn.execute("SELECT * FROM traces WHERE trace_id = ?", (trace_id,)).fetchone()
        if row is None:
            return None
        trace = dict(row)

        events: list[dict[str, Any]] = []
        raw_event_count = 0
        if _has_cols(schema, "trace_events", "id", "trace_id", "seq", "kind", "payload_json", "created_at"):
            if include_raw:
                events = _trace_events(conn, trace_id)
            else:
                raw_event_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM trace_events WHERE trace_id = ? AND kind IN ('pi_raw_event', 'pi_stdout')",
                        (trace_id,),
                    ).fetchone()[0]
                )
                events = _trace_events(conn, trace_id, "AND kind NOT IN ('pi_raw_event', 'pi_stdout')")

        model_calls: list[dict[str, Any]] = []
        if _has_cols(
            schema,
            "model_calls",
            "id",
            "trace_id",
            "backend",
            "model",
            "purpose",
            "request_json",
            "response_text",
            "status",
            "duration_seconds",
            "created_at",
        ):
            for mc in conn.execute(
                "SELECT id, backend, model, purpose, request_json, response_text, status, duration_seconds, created_at "
                "FROM model_calls WHERE trace_id = ? ORDER BY id",
                (trace_id,),
            ).fetchall():
                item = dict(mc)
                item["request"] = _safe_json_loads(item.pop("request_json"))
                model_calls.append(item)

        tool_logs: list[dict[str, Any]] = []
        if _has_cols(
            schema,
            "tool_logs",
            "id",
            "trace_id",
            "tool_name",
            "args_json",
            "result_preview",
            "is_error",
            "duration_ms",
            "created_at",
        ):
            for tl in conn.execute(
                "SELECT id, tool_name, args_json, result_preview, is_error, duration_ms, created_at "
                "FROM tool_logs WHERE trace_id = ? ORDER BY id",
                (trace_id,),
            ).fetchall():
                item = dict(tl)
                item["is_error"] = bool(item["is_error"])
                item["args"] = _safe_json_loads(item["args_json"])
                tool_logs.append(item)

    tokens = _aggregate_trace_tokens({trace_id: [(e["kind"], e["payload"]) for e in events]}).get(
        trace_id, _empty_tokens()
    )
    result = {
        "trace": trace,
        "events": events,
        "model_calls": model_calls,
        "tool_logs": tool_logs,
        "tokens": tokens,
    }
    if not include_raw:
        result["raw_event_count"] = raw_event_count
    return result
