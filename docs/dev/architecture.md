# Talos System Architecture

Talos is a single-user, multi-channel personal agent service that bridges **Telegram** (forum topics or dedicated bots), an **Obsidian vault** (Markdown notes, channel prompts, skills, memory, attachments), a **local SQLite database** (conversations, traces, HealthKit samples, sync state), and **pluggable agent backends** (OpenAI Responses API and Pi).

## High-Level Component Map

```mermaid
flowchart LR
    TG["Telegram Bots / Topics"] --> SVC["service.py<br/>Telegram + Polling Loops"]
    GR["Granola API"] --> GRAN["granola.py<br/>Granola Sync"]
    GRAN --> SVC
    ZO["Zotero API"] --> SVC
    IOS["iOS TalosHealth App"] -->|"Tailscale -> receiver.py"| HLTH["health/<br/>Importer & Overview"]
    HLTH --> DB[("SQLite<br/>talos.db")]

    SVC --> AR["agent.py<br/>AgentRunner"]
    AR --> VAULT["config.py + vault.py<br/>Config & VaultSandbox"]
    AR --> MEM["memory/<br/>Prompt, Tools & Dream"]
    AR --> PAP["papers/<br/>Pipeline & Zotero"]
    AR --> GMCP["google_mcp/<br/>Workspace MCP & Approvals"]
    AR --> IMP["improvements.py<br/>Trace Handoffs"]
    AR --> DB

    AR --> B_OAI["backends/openai.py"]
    AR --> B_PI["backends/pi.py + pi_local.py"]

    B_PI -->|"MCP stdio -> Unix socket"| BRK["backends/mcp_broker.py<br/>Per-turn ToolBroker"]
    B_OAI --> EXEC["tool_executor.py<br/>& tool_schemas.py"]
    BRK --> EXEC
    EXEC --> VAULT
    EXEC --> DB
    EXEC --> MEM
    EXEC --> PAP
    EXEC --> GMCP
    EXEC --> HLTH
    EXEC --> IMP

    VAULT --> FS[("Obsidian Vault<br/>Markdown & Media")]
    DASH["health/dashboard.py<br/>Read-only Web UI"] -->|"RO SQLite"| DB
```

## Runtime Request Lifecycle (Telegram Turn)

1. **Ingress (`src/talos/service.py`)**: A Telegram update arrives via long-polling (primary bot or a per-channel dedicated bot configured via `bot_token_env`). `service.py` enforces `telegram.allowed_user_id` on every message except `/id`.
2. **Media & Preprocessing (`service.py`, `papers/pipeline.py`)**:
   - Voice notes are transcribed via OpenAI or local `faster-whisper` (`[transcription]`).
   - Photos are saved under `vault.attachments_dir` and recorded in SQLite (`message_attachments`) with SHA-256 hashes (image bytes are never stored in SQLite).
   - PDF documents on paper-enabled channels are saved under `DataLake/Papers/`.
   - `/new` starts a new conversation epoch (earlier messages stay searchable in SQLite; if `memory.toml` sets `dream.run_on_new_epoch = true`, a non-blocking channel dream is triggered).
3. **Channel Serialization & Trace Scope (`service.py`, `tracing.py`)**: Each channel processes turns sequentially under a per-channel lock. `trace_scope` opens a correlated trace record in SQLite (`traces`, `trace_events`, `model_calls`, `tool_logs`).
4. **Prompt & Context Assembly (`agent.py`, `config.py`, `vault.py`, `memory/prompt.py`, `health/overview.py`, `papers/pipeline.py`, `google_mcp/tools.py`)**:
   - Loads `Agents/Channels/<channel>/channel.yaml` and `SYSTEM.md` plus enabled `Agents/Skills/<skill>/SKILL.md` files.
   - Injects bounded **Global** and **Channel** Markdown memory sections from `Agents/Memory/` (when `memory.toml` is enabled).
   - For the designated health channel, injects a bounded read-only `health_overview` snapshot.
   - For paper-enabled channels, `prepare_paper_turn` runs Python-owned intake/acquisition when a paper URL, DOI, or PDF is detected.
5. **Backend Execution (`src/talos/backends/`)**:
   - **`openai`**: Direct OpenAI Responses API loop with native function calling.
   - **`pi`**: Launches an isolated local Pi process (`pi_local.py`) configured against an OpenAI-compatible endpoint (e.g., DGX Spark vLLM or `llama.cpp`), exposing channel tools through a per-turn Unix-socket MCP `ToolBroker` (`mcp_broker.py` + `mcp_bridge.py`).
6. **Tool Dispatch (`tool_schemas.py`, `tool_executor.py`)**: Every tool call is validated against the channel's active tool set and step limit, executed through `VaultSandbox` / `ConversationStore` / subsystem handlers and logged to `tool_logs`.
7. **Reply & Persistence (`agent.py`, `conversation_store.py`, `service.py`)**: The assistant reply is saved to SQLite `messages`, the trace is finalized with outcome/usage, and the reply is chunked and sent back to Telegram.

## Background Loops & Auxiliary Services

Running `uv run talos serve` starts one asyncio runtime hosting:

| Background Loop / Server | Module | Trigger / Cadence | Purpose |
| --- | --- | --- | --- |
| Telegram bot pollers | `service.py` | Continuous long-polling | Primary bot + any per-channel dedicated bots |
| Granola poller | `granola.py`, `service.py` | `granola.poll_interval_minutes` | Sync for Granola folders with conflict/backoff handling |
| Zotero poller | `service.py`, `papers/zotero_sync.py` | `zotero.poll_interval_minutes` | Incremental Zotero group library sync to vault notes |
| Channel heartbeats | `service.py`, `agent.py` | Per-channel `heartbeat.interval_hours` + `active_hours` | Periodic proactive check-in turns posted to `telegram.chat_id` |
| Memory dreaming loop | `memory/scheduler.py`, `memory/dream.py` | `memory.toml` `dream.interval_hours` + `active_hours` | Offline Channel & Global memory consolidation |
| Trace retention pruner | `service.py`, `conversation_store.py` | Periodic / startup | Prunes traces & Pi session files older than `logging.trace_retention_days` |

### Services Accepting Incoming Connections

`talos serve` itself **accepts no incoming network connections**—it is strictly outbound-only (Telegram long-polling, Granola and Zotero API polling, and outbound model API calls). When using the `pi` backend, `ToolBroker` (`src/talos/backends/mcp_broker.py`) creates only an ephemeral per-turn local Unix domain socket for the Pi subprocess on the same host, not a TCP listener.

The only services that listen for incoming TCP/HTTP connections are three standalone loopback services (run outside `talos serve`, typically fronted by Tailscale Serve) plus the optional external local LLM server:

| Service | Entry Point / Module | Default Bind | Auth Mechanism | Purpose |
| --- | --- | --- | --- | --- |
| **Health Ingestion Receiver** | `talos.health.receiver.main` (`src/talos/health/receiver.py`) | `127.0.0.1:8767` | `Authorization: Bearer <TALOS_HEALTH_RECEIVER_TOKEN>` (behind Tailscale Serve HTTPS) | Accepts HealthKit JSON batch uploads (`POST /v1/batches`, `GET /v1/capabilities`) from the iOS `TalosHealth` app |
| **Health Dashboard** | `python -m talos.health.dashboard` (`src/talos/health/dashboard.py`) | `127.0.0.1:8768` | `Tailscale-User-Login` exact match (`TALOS_HEALTH_ALLOWED_LOGIN`) | Read-only web UI (`/` + `/api/health`) querying `talos.db` in SQLite `mode=ro` + `PRAGMA query_only` |
| **Observability Dashboard** | `python -m talos_observability` (`src/talos_observability/app.py`) | `127.0.0.1:8769` (`TALOS_OBS_HOST` / `TALOS_OBS_PORT`) | Optional `Tailscale-User-Login` exact match (`TALOS_OBS_ALLOWED_LOGIN`; required if non-loopback) | Read-only developer web UI & JSON API (`/`, `/api/overview`, `/api/traces`, `/api/memory`) (see [Observability Dashboard](components/observability.md)) |
| **Local LLM Server** *(external, optional)* | Self-hosted vLLM or `llama-server` | `127.0.0.1:8000` | None (loopback-only) | OpenAI-compatible endpoint consumed by Talos's `pi` backend |

## Persistence Split: Vault vs. SQLite

| Store | Location | Owns | Characteristics |
| --- | --- | --- | --- |
| **Obsidian Vault** | `[vault].path` | User notes, channel configs (`channel.yaml`, `SYSTEM.md`), skills (`SKILL.md`), Markdown memory (`Agents/Memory/`), saved photos (`DataLake/imgs`), PDFs (`DataLake/Papers`), Granola notes, `Improvements/` bundles | Human-editable Markdown & media; synced across devices externally (e.g., Obsidian Sync); accessed by agents strictly via `VaultSandbox` |
| **SQLite Database** | `[storage].db_path` (default `talos.db`) | Conversation history & epochs, attachment metadata, tool logs, execution traces (`traces`, `trace_events`, `model_calls`), Granola/Zotero/Health poll & sync state, HealthKit samples & deletions, paper jobs/checkpoints, memory dream cursors | Local operational state; WAL mode; private to the Talos host |

## Trust & Security Boundaries

1. **Telegram Authorization**: Only `telegram.allowed_user_id` can interact with Talos (except `/id`, which returns IDs for initial setup).
2. **Vault Sandboxing (`VaultSandbox`)**: All agent file operations use vault-relative paths resolved against `[vault].path` with symlink/escape checks. Configured `ignore_folders`, per-channel `exclude_folders`, and the memory directory (`Agents/Memory`) are hidden from generic vault tools. Channel configs, skills, and prompts are write-protected from agent edits.
3. **Channel-Scoped Tool Gating**: Tools are granted per channel based on configuration (`zotero_group_id`, memory policy, health channel, or `improvements` channel). `execute_tool` re-verifies channel eligibility at execution time.
4. **Shared Trace Logging (`tracing.py`)**: All channels use the same unredacted trace and tool logging. Pi sessions are persisted when configured, and the `improvements` channel can inspect Health messages and traces.
5. **Network & Proxy Boundaries**:
   - Paper PDF downloads (`papers/download.py`) validate public IPs and pin resolved addresses to prevent SSRF.
   - Local inference servers, the health receiver (`127.0.0.1:8767`), the health dashboard (`127.0.0.1:8768`), and the observability dashboard (`127.0.0.1:8769`) bind to `127.0.0.1` by default. `receiver.py` requires a bearer token (`TALOS_HEALTH_RECEIVER_TOKEN`), `dashboard.py` requires an exact `Tailscale-User-Login` header (`TALOS_HEALTH_ALLOWED_LOGIN`), and `talos_observability` enforces `Tailscale-User-Login` when `TALOS_OBS_ALLOWED_LOGIN` is set (required for any non-loopback bind).
   - The `pi` backend runs as the host OS user; Talos scopes its Talos tool access through the per-turn MCP broker, but does not OS-sandbox the Pi binary itself.

## Next Steps

Dive into any subsystem in [Component Developer Guides](README.md#component-developer-guides).
