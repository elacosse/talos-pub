# Observability Dashboard

## Overview

`src/talos_observability/` is a standalone, read-only, channel-agnostic developer web dashboard and JSON API for inspecting Talos execution errors, friction signals, backend/model performance, background pollers, and memory system health. It lives in its own top-level package outside `src/talos/` so it has zero import-time or runtime coupling to the critical bot runtime.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos_observability/__init__.py` | Minimal public export | `create_app` |
| `src/talos_observability/__main__.py` | Module entrypoint for `python -m talos_observability` | `main` |
| `src/talos_observability/db.py` | Shared read-only SQLite connection (`mode=ro`, `PRAGMA query_only=ON`) and schema helpers | `DatabaseUnavailableError`, `InvalidParameterError`, `_connect_ro`, `_table_columns`, `_has_cols`, `_channel_epoch_stats` |
| `src/talos_observability/queries.py` | Schema-tolerant read-only SQLite overview and trace queries | `get_overview`, `list_traces`, `get_trace_detail`, `get_raw_trace_events` |
| `src/talos_observability/memory_queries.py` | Read-only Markdown memory scanner, dream-state overview, and bounded file reader | `MemoryBudgets`, `MemoryUnavailableError`, `MemoryFileNotFoundError`, `get_memory_overview`, `read_memory_file` |
| `src/talos_observability/app.py` | FastAPI app factory, security headers + optional `Tailscale-User-Login` guard, JSON API routes, static asset serving, env-var runner | `create_app`, `main` |
| `src/talos_observability/assets/` | Zero-build vanilla HTML/CSS/JS developer UI (`index.html`, `styles.css`, `app.js`) | Overview, Traces waterfall, Memory inspector |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    DB[("SQLite<br/>talos.db (WAL)")] -->|"mode=ro + query_only"| RO["talos_observability/db.py<br/>RO SQLite & Schema Helpers"]
    RO --> Q["talos_observability/queries.py<br/>Overview & Trace Queries"]
    RO --> MQ["talos_observability/memory_queries.py<br/>Memory Scanner & Reader"]
    MEM[("Vault<br/>Agents/Memory/*.md")] -->|"ro mount (optional)"| MQ
    Q --> APP["talos_observability/app.py<br/>FastAPI on 127.0.0.1:8769"]
    MQ --> APP
    APP --> UI["Zero-build UI<br/>Overview · Traces · Memory"]
```

- **Overview (`/api/overview`)**: Prioritizes error triage and feature-development insights—grouped recurring error patterns, friction/capability-gap signals (`tool_rejected`, `pi_timeout_output`, `step_limit`, `blocked`, `conflict`), tool usage/error/latency hotspots windowed via correlated `traces.created_ts`, `(backend, model)` performance & deduplicated token usage, `kind` breakdown (`turn`, `heartbeat`, `dream`), dynamic per-channel stats with `/new` epoch context counts, and generic `poll_status`.
- **Traces (`/api/traces`, `/api/traces/{trace_id}`)**: Filterable by dynamic channel, kind, status, backend, range, text search (`q`), and a `problems_only=true` preset catching both non-OK traces and completed turns with silent tool errors/rejections. Renders structured waterfall cards for Talos event kinds, highlights errors with a jump-to-first-error control and copyable Markdown summary, collapses verbose raw streams (`pi_raw_event`, `pi_stdout`) by default, and renders any unknown future event kind as formatted JSON.
- **Memory (`/api/memory`, `/api/memory/file`)**: Discovers `global` and all channel scopes dynamically (excluding `channel = 'global'` from channel scopes), computes exact per-channel undreamed message backlogs (`COUNT(*) FROM messages WHERE channel = ? AND id > last_message_id`), reports channel `/new` epochs, checks `global` `pending_update` against channel index mtimes, displays separate global vs. channel line/char budgets, links recent `dream` traces and live `memory_*` tool calls, and serves bounded (65,536-byte) read-only Markdown previews.

Trace detail clients receive all events by default. The dashboard requests `GET /api/traces/{trace_id}?include_raw=false` to receive visible events and `raw_event_count` without raw payloads. When the user selects Show raw, `GET /api/traces/{trace_id}/raw-events` returns the raw events in timeline order. Both endpoints use the same access controls and read-only database connection.

## Configuration & Interfaces

Run locally:

```bash
TALOS_OBS_DB_PATH=talos.db \
TALOS_OBS_MEMORY_DIR=/path/to/vault/Agents/Memory \
uv run python -m talos_observability
```

| Environment Variable | Default | Purpose |
| --- | --- | --- |
| `TALOS_OBS_DB_PATH` | `talos.db` | Path to SQLite database opened strictly read-only |
| `TALOS_OBS_MEMORY_DIR` | *(unset)* | Optional path to `<vault>/Agents/Memory` for budget stats & read-only previews |
| `TALOS_OBS_HOST` | `127.0.0.1` | Bind host; non-loopback requires `TALOS_OBS_ALLOWED_LOGIN` |
| `TALOS_OBS_PORT` | `8769` | Listen port |
| `TALOS_OBS_ALLOWED_LOGIN` | *(unset)* | Optional exact ASCII `Tailscale-User-Login` header guard |
| `TALOS_OBS_GLOBAL_MAX_LINES` / `TALOS_OBS_GLOBAL_MAX_CHARS` | `100` / `4000` | Global memory index budget thresholds |
| `TALOS_OBS_CHANNEL_MAX_LINES` / `TALOS_OBS_CHANNEL_MAX_CHARS` | `100` / `4000` | Channel memory index budget thresholds |
| `TALOS_OBS_STALE_RUNNING_SECONDS` | `900` | Threshold after which a `running` trace is flagged as stale |

## Invariants, Security & Gotchas

- **Zero runtime coupling**: Tested in a fresh subprocess (`test_runtime_isolation_no_talos_imports`) to guarantee importing `talos_observability` never loads `talos` or any critical runtime module.
- **SQLite WAL in Docker**: Mount `/vault` read-only and `/data` with matching non-root UID/GID so SQLite WAL `-shm` mmap works cleanly alongside `talos` without creating root-owned files, while SQLite enforces read-only via `?mode=ro` and `PRAGMA query_only=ON`.
- **Path containment & security headers**: `/api/memory/file` validates channel/topic slugs (`^[A-Za-z0-9][A-Za-z0-9._-]*(\.md)?$`) and verifies resolved paths remain inside `TALOS_OBS_MEMORY_DIR`. All responses include `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and a strict self-only CSP.

## Testing & Related Docs

```bash
uv run pytest tests/test_observability_queries.py tests/test_observability_app.py --no-cov
```

- Related docs: [System Architecture](../architecture.md), [Storage & Tracing](storage-and-tracing.md), [Memory & Dreaming](memory.md).
