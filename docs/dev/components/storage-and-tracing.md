# Storage & Tracing

## Overview

`src/talos/conversation_store.py` manages Talos's local SQLite database (`talos.db`), persisting channel conversation history, `/new` epochs, photo attachment metadata, tool logs, execution traces, and integration sync state. `src/talos/tracing.py` provides `contextvars`-based trace correlation, model-event snapshots and OpenAI response telemetry extraction shared across all backends and subsystems.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/conversation_store.py` | SQLite connection setup, schema initialization, conversation/epoch queries, attachment persistence, public facade | `ConversationStore` |
| `src/talos/trace_store.py` | Trace, event, model-call, and tool-log persistence and pruning mixin | `TraceStoreMixin` |
| `src/talos/integration_store.py` | Granola file/conflict state, poll status, webhook idempotency, and Zotero snapshot mixin | `IntegrationStoreMixin` |
| `src/talos/tracing.py` | Active trace context propagation, sequence counters, model-event snapshots, OpenAI usage extraction | `TraceState`, `trace_scope`, `current_trace`, `current_trace_id`, `seq_counter`, `record_model_event`, `mark_trace_outcome`, `extract_openai_telemetry` |

## How It Works (Flow & Architecture)

### SQLite Schema (`ConversationStore._init_db`)
`ConversationStore` initializes and manages the core tables (other subsystems such as `health`, `papers`, `memory`, and `google_mcp` share the same SQLite file via their own focused stores):

| Table(s) | Purpose |
| --- | --- |
| `channel_epochs`, `messages` | Per-channel conversation history segmented by `/new` epoch counters (`get_epoch`, `increment_epoch`, `add_message`, `get_recent_messages`, `search_history`) |
| `message_attachments` | Vault-relative paths and SHA-256 digests of Telegram photos attached to messages (the attachment table stores references; image data can appear in trace and tool records) |
| `traces`, `trace_events`, `model_calls`, `tool_logs` | End-to-end execution traces per turn/heartbeat, ordered event timeline, model token/latency telemetry, and tool call inputs/outputs |
| `webhook_events`, `poll_status` | Idempotency keys for incoming webhooks and last-run/error status for Granola, Zotero, and Health pollers |
| `zotero_sync_versions`, `zotero_sync_items` | Incremental Zotero library version cursors and synced item state |
| `granola_file_state`, `granola_conflicts` | Synced Granola note hashes and unresolved local-edit conflicts |

### Trace Correlation (`tracing.py`)
1. `AgentRunner` creates a `traces` row and enters `trace_scope(...)`, which binds a `TraceState` into a `contextvars.ContextVar` and tracks monotonic sequence numbers (`next_seq` / `seq_counter`).
2. Backends, `execute_tool`, and integrations call `current_trace()` / `current_trace_id()` to attach `model_calls`, `tool_logs`, and `trace_events` to the active turn without threading trace IDs through every function signature.
3. The runner records the final status, duration, and outcome when the turn exits (`mark_trace_outcome`); `trace_scope` resets the context.

## Configuration & Interfaces

- **`config.toml` `[storage]`**: `db_path` (default `"talos.db"`, relative to working directory unless absolute).
- **`config.toml` `[logging]`**:
  - `trace_retention_days` (default `30`; `<= 0` disables automatic pruning)
  - `pi_session_dir` optionally enables persistent Pi session files for every channel.
  - `openai_store` (default `false`; controls OpenAI server-side response storage)
- **Structured stderr logging (`TALOS_LOG_LEVEL`)**: `run_service()` calls `configure_logging()` to emit single-line JSON records (`timestamp`, `level`, `logger`, `message`, optional `trace_id`, optional `exception`) to stderr. Defaults to `INFO` while clamping noisy third-party loggers (`httpx`, `httpcore`, `telegram`, `telegram.ext`) to `WARNING` unless `TALOS_LOG_LEVEL=DEBUG`.
- **CLI inspection**: `talos traces list` and `talos traces show <trace_id>` query `ConversationStore` traces.

## Invariants, Security & Gotchas

- **Complete records**: Trace events and model/tool records are stored without channel-specific redaction or payload truncation. They can include health data, credentials, and base64 media. Protect the database, Pi session files, and backups accordingly. Previously redacted data cannot be recovered.
- **Model snapshots**: `record_model_event` snapshots OpenAI request and response payloads, including memory dreams, at each step.
- **Pi stream diagnostics**: `pi_stdout` stores decoded stdout and `pi_raw_event` stores parsed events. `pi_decode_error` stores the encoding, byte position, reason, and both raw streams as base64 when either stream is invalid UTF-8. `pi_timeout_output` retains partial raw streams as base64 after a timeout. Decode a stream with `base64.b64decode(payload["stdout_base64"])` after loading the event JSON; do not assume the bytes are valid text.
- **WAL mode & read-only readers**: SQLite runs in WAL mode. Read-only consumers like the health dashboard (`mode=ro`) still require SQLite to access WAL coordination files in the database directory.
- **Context window vs. searchable history**: `/new` increments `channel_epochs`, which resets the active turn prompt window (`get_recent_messages`), while `search_history` continues to search across prior epochs.

## Testing & Related Docs

```bash
uv run pytest tests/test_tracing.py tests/test_history_limit.py \
  tests/test_talos.py tests/test_poll_status.py --no-cov
```

- Related docs: [System Architecture](../architecture.md), [Agent & Tools](agent-and-tools.md), [Improvements Channel](improvements.md).
