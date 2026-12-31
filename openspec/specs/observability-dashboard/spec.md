# observability-dashboard Specification

## Purpose

Provides a standalone, read-only, channel-agnostic developer web dashboard and JSON API for inspecting Talos agent execution logs, latency and error patterns, background polling health, and memory system state without coupling to the critical bot runtime.

## Requirements


### Requirement: Standalone read-only execution and schema tolerance
The observability service SHALL run as an independent read-only top-level package (`python -m talos_observability`) with zero import-time or runtime dependency on `talos` critical runtime modules, and SHALL tolerate missing or evolved database tables and columns without crashing.

#### Scenario: Zero coupling to critical runtime on startup
- **WHEN** `talos_observability` is imported or started via `python -m talos_observability`
- **THEN** no `talos` runtime modules (`talos`, `talos.cli`, `talos.agent`, `talos.service`, `talos.memory`, `talos.backends`, `talos.vault`, `talos.tool_executor`) are imported

#### Scenario: Read-only database enforcement
- **WHEN** the observability service queries the configured SQLite database
- **THEN** it opens the database using an encoded `file:` URI in read-only mode (`mode=ro`) with `PRAGMA query_only = ON` and never creates, alters, or writes database rows or files

#### Scenario: Missing optional tables or columns
- **WHEN** the configured database lacks optional tables (such as `memory_dream_state`, `poll_status`, `messages`, or `trace_events`) or lacks newly added columns
- **THEN** API endpoints return HTTP 200 with empty collections or null fields for the unavailable sections rather than returning HTTP 500

#### Scenario: Unavailable database file
- **WHEN** the configured SQLite database path does not exist or cannot be opened
- **THEN** JSON API endpoints return HTTP 503 with a structured JSON error payload

### Requirement: Single-developer access control and security headers
The observability service SHALL default to loopback-only binding (`127.0.0.1`), refuse unauthenticated non-loopback binding, and enforce optional header-based access control when configured for remote proxy exposure.

#### Scenario: Loopback access without remote login guard
- **WHEN** the allowed-login setting is unset and the service binds to a loopback address (`127.0.0.1`, `::1`, or `localhost`)
- **THEN** the service serves the dashboard UI and JSON API responses with `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and a strict self-only `Content-Security-Policy`

#### Scenario: Tailscale login guard enabled
- **WHEN** an allowed ASCII Tailscale login is configured and a request arrives without an exact matching `Tailscale-User-Login` header
- **THEN** the service responds with HTTP 403 and a JSON error payload

#### Scenario: Unsafe or invalid access configuration
- **WHEN** the configured allowed login contains leading/trailing whitespace or non-ASCII characters, OR the configured bind host is non-loopback without an allowed login configured
- **THEN** service startup fails fast with a validation error

### Requirement: Channel-agnostic overview for error inspection and feature insights
The observability service SHALL provide an overview endpoint and UI view prioritized for error triage and feature-development insights across all dynamically discovered channels for a selected time window (`1h`, `24h`, `7d`, `30d`, or `all`).

#### Scenario: Overview KPIs, grouped error patterns, and feature-insight signals
- **WHEN** the developer requests `GET /api/overview` for a valid time range
- **THEN** the response includes total runs, a dynamic `status_counts` map across all observed statuses, problem count and rate (`status NOT IN ('completed', 'running')`), average duration computed strictly over non-`running` traces, counts of active vs. stale `running` traces (older than the staleness threshold), grouped recurring error patterns (clustered by status, channel, and normalized error summary with count, last-seen timestamp, and sample `trace_id`), friction/capability-gap signals (`tool_rejected` event counts with rejected tool names, `pi_timeout_output` counts, `step_limit`, `blocked`, and `conflict` counts), a dynamically discovered per-channel summary (including current `epoch` and active-epoch message count when `channel_epochs` and `messages` exist), a dynamic `(backend, model)` breakdown (runs, problem count/rate, average duration, deduplicated tokens), a dynamic `kind` breakdown (`turn`, `heartbeat`, `dream`, or any other observed kind), tool usage frequency alongside slowest and most-failing tools windowed via correlated `traces.created_ts`, recent problem traces, deduplicated token usage totals, and generic `poll_status` rows

#### Scenario: Invalid time range parameter
- **WHEN** a client requests `GET /api/overview` with an unsupported range value
- **THEN** the service responds with HTTP 422 with a JSON error payload

### Requirement: Filterable trace feed and error-first step waterfall
The observability service SHALL allow filtering, searching, and inspecting individual execution traces across all channels, kinds, statuses, and backends, including unknown future event kinds.

#### Scenario: Filtering, problems-only preset, and searching traces
- **WHEN** the developer requests `GET /api/traces` with any combination of `channel`, `kind`, `status`, `backend`, `range`, `problems_only=true` (matching traces with `status NOT IN ('completed', 'running')` OR at least one correlated `tool_logs.is_error = 1` or `tool_rejected`/`pi_timeout_output`/`error` event), `q` (text search across trace ID, error summary, tool name, or event payload), and bounded `limit`
- **THEN** the response returns matching trace summaries (including per-trace tool error/rejection counts) ordered newest-first alongside the dynamically discovered filter option values (`channels`, `kinds`, `statuses`, `backends`)

#### Scenario: Inspecting a trace timeline
- **WHEN** the developer requests `GET /api/traces/{trace_id}` for an existing trace
- **THEN** the response returns the trace header along with its correlated `events`, `model_calls`, and `tool_logs`, and the UI renders Talos event kinds (`user_prompt`, `final_reply`, `pi_message_end`, `pi_tool_execution_start`, `pi_tool_execution_end`, `pi_session`, `pi_timeout_output`, `pi_decode_error`, `openai_step`, `openai_tool`, `model_request`, `model_response`, `agy_step`, `cli_stdout`, `tool_rejected`, `stderr`, `error`) as structured cards, highlights failing/rejected steps with a jump-to-first-error control and a copyable Markdown diagnostic summary, collapses verbose raw-stream kinds (`pi_raw_event`, `pi_stdout`) by default behind a toggle, and renders any unknown event kind as a generic formatted JSON card

#### Scenario: Deduplicated token aggregation
- **WHEN** a trace contains overlapping token usage records across `pi_message_end`/`pi_raw_event` or `openai_step`/`model_response`/`model_calls`
- **THEN** token totals are computed using deterministic per-trace source precedence without double-counting duplicate records

#### Scenario: Missing trace ID
- **WHEN** the developer requests `GET /api/traces/{trace_id}` for a trace ID that does not exist
- **THEN** the service responds with HTTP 404 with a JSON error payload

### Requirement: Memory system monitoring and read-only file inspection
The observability service SHALL monitor the memory system across `global` and all dynamically discovered channels, combining SQLite dreaming state with optional read-only inspection of on-disk Markdown memory files.

#### Scenario: Per-scope dreaming status and accurate channel backlog
- **WHEN** the developer requests `GET /api/memory`
- **THEN** the response reports the top-level `global` scope and every channel scope discovered from `memory_dream_state`, `traces` (excluding `channel = 'global'`), `messages`, or memory files, including each scope's `last_dream_at`, `last_status`, `last_error`, `last_message_id`, exact per-channel undreamed message backlog (`SELECT COUNT(*) FROM messages WHERE channel = ? AND id > last_message_id`, or `null` if `messages` is absent), current channel `epoch` and active-epoch message count when available, recent `dream` traces, and recent live `memory_*` tool calls

#### Scenario: On-disk memory budget, global staleness, and topic inspection
- **WHEN** a readable memory directory is configured
- **THEN** `GET /api/memory` includes each scope's index line count, character count, budget utilization against separately configurable global and channel line/char budgets, last modified timestamp, a `pending_update` indicator on `global` when any channel index file was modified after `global`'s `last_dream_at` (or when `global` has never dreamed and channel indexes exist), and list of topic note filenames matching `^[A-Za-z0-9][A-Za-z0-9._-]*\.md$` (excluding hidden dotfiles), and `GET /api/memory/file?scope=global|channel[&channel=<slug>][&topic=<filename>]` returns the read-only UTF-8 Markdown content truncated at 65,536 bytes with a `truncated` boolean indicator

#### Scenario: Path traversal and invalid parameter protection on memory file reads
- **WHEN** a client requests `GET /api/memory/file` with invalid parameters, missing `channel` for `scope=channel`, hidden/dotfile names, or a path/symlink escaping the configured memory root
- **THEN** the service rejects the request with HTTP 400 (or HTTP 404 when the valid target file does not exist) and does not read outside the memory directory

#### Scenario: Memory directory not configured or absent
- **WHEN** no memory directory is configured or the directory does not exist on disk
- **THEN** `GET /api/memory` returns HTTP 200 with SQLite-backed dream state, backlog, and dream traces while marking filesystem inspection as unavailable, and `GET /api/memory/file` returns HTTP 503 with a JSON error payload

### Requirement: Standalone Docker Compose deployment
The repository SHALL include a standalone Docker Compose configuration that runs the observability service as an independent non-root container alongside the Talos stack without altering the main `talos` service or `/data` file ownership.

#### Scenario: Independent non-root container startup
- **WHEN** the developer launches the observability compose file against the shared Talos `/data` and `/vault` paths
- **THEN** the container runs `python -m talos_observability` as `${TALOS_UID:-1000}:${TALOS_GID:-1000}`, binds on loopback port `8769` by default, mounts `/vault` read-only and `/data` with `create_host_path: false`, and accesses `/data/talos.db` without interfering with the running `talos` service

### Requirement: Deferred raw trace events
The dashboard SHALL defer raw Pi event payloads until the developer requests them, while preserving the existing full-detail API response by default.

#### Scenario: Initial trace inspection
- **WHEN** the developer opens a trace in the dashboard
- **THEN** the dashboard displays the non-raw timeline, token totals, and raw event count without requesting raw event payloads

#### Scenario: Show raw events
- **WHEN** the developer requests raw events for the selected trace
- **THEN** the dashboard loads and displays all raw events in timeline order alongside the other events

#### Scenario: Raw event request fails
- **WHEN** the raw event request fails
- **THEN** the dashboard retains the visible trace, reports the failure, and allows a retry

#### Scenario: Trace selection changes during loading
- **WHEN** the developer selects another trace before a request completes
- **THEN** the earlier response does not replace the selected trace or its events

#### Scenario: Existing API clients
- **WHEN** a client requests trace details without the new opt-in parameter
- **THEN** the response retains the existing full event list and token totals

#### Scenario: Missing optional event data
- **WHEN** the database has no event table or the trace has no raw events
- **THEN** the dashboard displays the available trace details without offering an unusable raw event control

### Requirement: Exclude legacy health polling status
The overview SHALL omit the legacy `health` poll row because the health receiver accepts pushed batches.

#### Scenario: Legacy row predates later imports
- **WHEN** the database contains a legacy `health` row with a past failure
- **THEN** the overview omits that row and continues to report the other pollers
- **AND** the read leaves the row and health import history intact

### Requirement: Health ingestion freshness and non-complete paper jobs in overview
The observability overview (`GET /api/overview`) SHALL report read-only health ingestion freshness derived from `health_batches` and active non-complete `paper_jobs`, while remaining schema-tolerant when either table or optional `lease_owner` column is absent.

#### Scenario: Health ingestion stats derived from health_batches
- **WHEN** `health_batches` exists in `talos.db` and the developer requests `GET /api/overview`
- **THEN** the response includes a `health_ingestion` object with `latest_imported_at`, `total_batches`, `batches_in_range`, and `metrics_count`, and omits any legacy `integration = 'health'` row from `poll_status`

#### Scenario: Non-complete paper jobs surfaced in overview
- **WHEN** `paper_jobs` contains rows whose `stage != 'complete'`
- **THEN** `GET /api/overview` includes a `paper_jobs` list (bounded, ordered by most recent) containing `id`, `channel`, `identity`, `stage`, and `lease_owner` (or `null` when absent) for each non-complete job

#### Scenario: Optional tables absent
- **WHEN** `health_batches` or `paper_jobs` does not exist in the SQLite database
- **THEN** `GET /api/overview` returns HTTP 200 with `health_ingestion: null` and `paper_jobs: []`

### Requirement: Optional read-only inference health probe
When `TALOS_OBS_INFERENCE_URL` is configured, the observability overview (`GET /api/overview`) SHALL perform a bounded-timeout read-only `GET /health` probe against that loopback or configured endpoint and report its status without failing the overview response if the server is unreachable.

#### Scenario: Inference probe configured and healthy
- **WHEN** `TALOS_OBS_INFERENCE_URL` is set and `GET <url>/health` returns HTTP 200 JSON within the timeout
- **THEN** `GET /api/overview` includes an `inference` object reporting `state: "ok"`, `status_code: 200`, `latency_ms`, and available health metadata (such as `model`, `warming`, `backend`, and `memory`)

#### Scenario: Inference probe unreachable or times out
- **WHEN** `TALOS_OBS_INFERENCE_URL` is set and the health request fails, returns a malformed HTTP response, or exceeds the short timeout (`<= 2s`)
- **THEN** `GET /api/overview` still returns HTTP 200 and includes `inference` with `state: "error"` and a concise `error` reason

#### Scenario: Inference probe unset
- **WHEN** `TALOS_OBS_INFERENCE_URL` is unset or blank
- **THEN** `GET /api/overview` makes no outbound HTTP request and returns `inference: null`

### Requirement: Actionable symptom-based overview alerts
The observability overview (`GET /api/overview`) and dashboard UI SHALL compute and display an `alerts` list highlighting active operational problems so recurring silent failures are immediately visible.

#### Scenario: Active alerts generated from observed state
- **WHEN** any of the following conditions holds during `GET /api/overview`:
  - a scope in `memory_dream_state` has `last_status` in `('error', 'conflict')` or `blocked_message_id > 0`
  - an active `poll_status` integration (excluding legacy `'health'`) has `state` not in `('healthy', 'running')`
  - `health_batches` is non-empty and its `latest_imported_at` is older than 24 hours
  - `stale_running` traces count is greater than 0
  - `TALOS_OBS_INFERENCE_URL` is configured and its probe returns `state != "ok"`
- **THEN** `GET /api/overview` includes one structured alert entry per triggered condition with `severity` (`"page"` or `"ticket"`), `code`, `title`, and `detail`, and the dashboard UI renders an alert banner at the top of the overview

#### Scenario: Healthy system emits empty alerts list
- **WHEN** none of the alert conditions hold
- **THEN** `GET /api/overview` returns `alerts: []` and the dashboard UI shows no alert banner
