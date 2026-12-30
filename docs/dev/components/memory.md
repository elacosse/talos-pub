# Memory & Dreaming

## Overview

`src/talos/memory/` implements a modular, human-editable **Global** and **Per-Channel** Markdown memory subsystem stored inside the vault (`Agents/Memory/` by default). It supports bounded runtime prompt injection on every turn, scoped live memory tools during agent turns, and offline **Channel Dreaming** and **Global Dreaming** consolidation passes backed by SQLite cursor/hash state.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/memory/config.py` | Dedicated `memory.toml` loader, schema validation, and per-channel policy resolution | `MemoryConfig`, `StorageMemoryConfig`, `InjectionConfig`, `LiveToolsConfig`, `DreamConfig`, `ChannelMemoryPolicy`, `resolve_memory_config_path`, `load_memory_config` |
| `src/talos/memory/store.py` | Vault Markdown storage with per-scope locks, atomic writes, SHA-256 optimistic concurrency, and bounded index rendering | `MemoryStore`, `MemoryConflictError`, `validate_topic_name` |
| `src/talos/memory/prompt.py` | Renders bounded Global and Channel memory blocks injected into `build_runtime_context` | `build_memory_context` |
| `src/talos/memory/tools.py` | Scoped live memory tool schemas and execution dispatcher | `active_memory_tools`, `execute_memory_tool` (`memory_list`, `memory_read`, `memory_append`, `memory_edit`, `memory_write`, `memory_delete`) |
| `src/talos/memory/state.py` | SQLite operational state (`memory_dream_state`) tracking channel message cursors and global channel-memory hashes | `MemoryDreamStateStore`, `DreamState` |
| `src/talos/memory/dream.py` | Offline Channel and Global Dreaming runner using an OpenAI-compatible tool loop | `DreamRunner`, `DreamResult` |
| `src/talos/memory/scheduler.py` | Async dream coordinator and background scheduler checking `interval_hours` and `active_hours` to run periodic dreams | `DreamCoordinator`, `dream_tick`, `dream_loop` |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    MFILE["Vault Agents/Memory/<br/>global.md, global/*.md<br/>channels/<ch>.md, channels/<ch>/*.md"] <--> STORE["MemoryStore<br/>(locks + SHA-256 checks)"]
    STORE -->|"bounded index"| PROMPT["build_memory_context<br/>(injected every turn)"]
    STORE <-->|"live tools"| TOOLS["execute_memory_tool<br/>(policy-gated per channel)"]
    SCHED["dream_loop / /dream / /new"] --> RUNNER["DreamRunner"]
    STATE[("SQLite<br/>memory_dream_state")] <--> RUNNER
    RUNNER <--> STORE
```

1. **Vault Storage Layout (`store.py`)**:
   - Global index: `<storage.dir>/global.md` and topic notes `<storage.dir>/global/<topic>.md`.
   - Channel index: `<storage.dir>/channels/<channel>.md` and topic notes `<storage.dir>/channels/<channel>/<topic>.md`.
   - Topic names are validated via `validate_topic_name` to prevent path traversal.
2. **Runtime Injection (`prompt.py`)**: On every turn, `build_memory_context` reads the live Markdown index files from disk and truncates them to `max_global_lines` / `max_global_chars` and `max_channel_lines` / `max_channel_chars` so prompts stay lean.
3. **Live Memory Tools (`tools.py`)**: When `[live_tools].enabled = true`, `active_memory_tools` exposes `memory_list`, `memory_read`, `memory_append`, `memory_edit`, `memory_write`, and `memory_delete` filtered by the channel's `ChannelMemoryPolicy` (`read_global`, `write_global`, `write_channel`).
4. **Offline Dreaming (`dream.py`, `state.py`, `scheduler.py`)**:
   - **Channel Dreaming**: Reads new messages since the channel's last cursor in `memory_dream_state` (up to `max_messages_per_dream` / `max_transcript_chars`) once at least `min_new_messages` have arrived, runs a bounded OpenAI-compatible tool loop (`max_steps`) with `search_history` and scoped memory tools, and advances the cursor on success.
   - **Global Dreaming**: Computes a hash across channel memory files (`compute_channels_hash`) and consolidates cross-channel facts into Global memory when channel memories have changed.
   - Triggered automatically by `dream_loop` (inside `dream.active_hours`), manually via `/dream` or `talos memory dream`, or on `/new` when `dream.run_on_new_epoch = true`.

## Configuration & Interfaces

- **Config file**: `memory.toml` placed next to `config.toml` (default: `config/memory.toml`; template: [`config/memory.example.toml`](../../../config/memory.example.toml)).
- **Sections**: top-level `enabled`, `[storage]` (`dir`), `[injection]` (`max_global_lines`, `max_global_chars`, `max_channel_lines`, `max_channel_chars`), `[live_tools]` (`enabled`, `default_read_global`, `default_write_global`, `default_write_channel`), `[dream]` (`enabled`, `interval_hours`, `active_hours`, `min_new_messages`, `max_messages_per_dream`, `max_transcript_chars`, `max_steps`, `run_on_new_epoch`, optional `model`, `base_url` — inheriting `[agent]` when omitted, `api_key_env`, `reasoning`), and optional `[channels.<name>]` overrides (`read_global`, `write_global`, `write_channel`, `dream_enabled`, `dream_focus`).
- **CLI & Telegram**: `talos memory ...` subcommands and Telegram `/dream`.
- **Dream recovery**: A step limit reduces the next batch. If one message still
  exceeds the step limit, scheduled retries stop and the message ID appears in
  the dream status. Inspect the status and retry with `/dream` after resolving
  the cause. The cursor advances only after every section succeeds.
- **Interrupted commits**: Talos stores pending memory edits in the state
  database and resumes them before the next write in that scope. If recovery
  reports a conflict, stop all Talos writers and back up the database and vault.
  Global dreams recover each channel before reading its memory index.
  Inspect the pending `memory_dream_journal` row privately: it can contain
  sensitive memory text. Reconcile the named note with its recorded prior and
  intended states before retrying recovery. Do not delete the journal to clear
  the error. Before rolling back to an older Talos version, resolve every
  pending journal and verify that `memory_dream_journal` is empty.

## Invariants, Security & Gotchas

- **Strict separation from generic vault tools**: `VaultSandbox` hides `storage.dir` (`Agents/Memory`) from `read_file`/`write_file`/`search_vault` so all agent access goes through `execute_memory_tool` and respects per-channel read/write policies.
- **Optimistic concurrency**: `MemoryStore` uses per-scope locks, atomic file replacement, and optional SHA-256 snapshot checks (`MemoryConflictError`) so concurrent live turns and background dream runs do not silently clobber edits.
- **OpenAI-compatible dream backend**: `DreamRunner` uses an OpenAI-compatible client (supporting OpenAI or local Spark vLLM/`llama.cpp` via `dream.base_url` and `dream.api_key_env`).
- **Live disk reads**: `memory.toml` is loaded at startup, while Markdown memory files are read fresh from disk on every turn so manual Obsidian edits take effect immediately.

## Testing & Related Docs

```bash
uv run pytest tests/test_memory_config.py tests/test_memory_store.py \
  tests/test_memory_tools.py tests/test_memory_dream.py \
  tests/test_memory_service.py --no-cov
```

- Related docs: [System Architecture](../architecture.md), [Vault & Configuration](vault-and-config.md), [Service & Integrations](service-and-integrations.md).
