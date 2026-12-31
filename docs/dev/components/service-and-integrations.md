# Service & Integrations

## Overview

`src/talos/service.py` is the long-running runtime host started by `talos serve`. It wires together Telegram bot routing (shared forum-topic bot plus optional per-channel dedicated bots), OpenAI voice transcription, photo and PDF intake, and background polling/scheduling loops for Granola, Zotero, channel heartbeats, and offline memory dreaming. `src/talos/poll_status.py` provides read-only inspection of poll and Granola conflict state for `talos status`.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/service.py` | Telegram routing, debouncing, media preprocessing, service lifecycle, Zotero poller | `TelegramRouter`, `MessageDebouncer`, `DebouncedMessage`, `service_lifespan`, `run_service`, `sync_zotero_groups`, `zotero_poll_loop`, `transcribe_audio`, `chunk_telegram_message` |
| `src/talos/granola.py` | Granola API client, Markdown rendering, conflict tracking, and background poller | `GRANOLA_API_BASE`, `GranolaClient`, `GranolaBackoff`, `GranolaConflict`, `granola_retry_delay`, `render_granola_markdown`, `process_granola_event`, `sync_recent_granola_notes`, `granola_poll_loop` |
| `src/talos/poll_status.py` | Read-only poll and Granola conflict queries backed by SQLite | `read_poll_status`, `status_for`, `read_granola_conflicts` |

## How It Works (Flow & Architecture)

```mermaid
flowchart TD
    TG["Telegram Update<br/>(text / voice / photo / PDF)"] --> AUTH["TelegramRouter.is_authorized<br/>(except /id)"]
    AUTH --> CMD{"Command?"}
    CMD -->|"/id"| ID["format_id_reply"]
    CMD -->|"/new"| NEW["handle_new_session<br/>(+ optional channel dream)"]
    CMD -->|"/dream"| DRM["run_channel_dream / run_global_dream"]
    CMD -->|"Message"| DEB["MessageDebouncer<br/>(coalesces rapid messages)"]
    DEB --> MEDIA["Preprocess media<br/>(transcribe voice / save photo / save PDF)"]
    MEDIA --> LOCK["Per-channel asyncio.Lock"]
    LOCK --> TURN["AgentRunner.run_turn"]
    TURN --> CHUNK["chunk_telegram_message -> Reply"]
```

- **Telegram Routing & Debouncing**: `TelegramRouter.resolve_channel` maps incoming messages either by dedicated bot token (`bot_token_env`) or by forum `topic_id`. `MessageDebouncer` coalesces rapid consecutive messages for the same channel before dispatching `process_channel_turn`. `TelegramRouter` also wires `GoogleMCPApprovalController` (`src/talos/google_mcp/telegram.py`) to handle `gmcp:` inline-button approval callbacks.
- **Per-Channel Serialization**: `TelegramRouter.channel_lock` ensures only one turn executes at a time per channel so conversation history, vault edits, and CLI agent turns do not race.
- **Voice, Photo & PDF Intake**:
  - `transcribe_audio` supports OpenAI (`gpt-4o-mini-transcribe` or configured model) and optional local `faster-whisper`.
  - `save_photo_attachment` writes JPEG photos under `vault.attachments_dir` and records SHA-256 metadata in SQLite `message_attachments`.
  - PDF documents sent to paper-enabled channels are saved under `DataLake/Papers/` and passed to the paper pipeline.
- **Granola Polling**: `granola_poll_loop` runs `sync_recent_granola_notes` on an interval, handling rate limits (`GranolaBackoff`, `granola_retry_delay`) and filename/content collisions (`GranolaConflict`).
- **Zotero, Heartbeats & Memory Dreaming**:
  - `zotero_poll_loop` calls `sync_zotero_groups` across all channels defining `zotero_group_id` (tracking partial failures via `ZoteroPartialSync`).
  - `TelegramRouter.heartbeat_loop` runs scheduled channel check-ins inside each channel's `heartbeat.active_hours` (`is_within_active_hours`) and posts replies to `telegram.chat_id`.
  - Memory dreaming is invoked on schedule (via `src/talos/memory/scheduler.py`), on `/dream`, or non-blockingly on `/new` when `dream.run_on_new_epoch = true`.

## Configuration & Interfaces

- **`config.toml` sections**: `[telegram]` (`allowed_user_id`, `chat_id`), `[transcription]` (`backend`, `model`, `device`), `[granola]` (`poll_interval_minutes`, `allowed_folder_ids`, `save_folder`), `[zotero]` (`poll_interval_minutes`).
- **Environment variables**: `TELEGRAM_BOT_TOKEN` (and any per-channel `bot_token_env`), `GRANOLA_API_KEY`, `ZOTERO_API_KEY`, `OPENAI_API_KEY`.
- **Telegram commands**:
  - `/id` — Returns user, chat, and topic IDs (works before `allowed_user_id` is configured).
  - `/new` — Starts a fresh conversation context window (optionally triggering a background channel dream).
  - `/dream` — Runs an on-demand memory dream pass for the current channel (or global).

## Invariants, Security & Gotchas

- **Single-user gate**: Every Telegram handler except `/id` rejects messages whose sender does not match `telegram.allowed_user_id` (and `0` rejects all normal messages).
- **Granola conflicts are non-destructive**: When a synced Granola note would collide with modified local content, Talos records a `GranolaConflict` in SQLite instead of overwriting; operators resolve it via `talos granola retry-conflict`.
- **Telegram message length**: `chunk_telegram_message` splits long replies to fit Telegram's message size limit without dropping content.
- **Heartbeat target**: Normal replies go to the incoming chat/topic, whereas scheduled heartbeats post to `[telegram].chat_id` (and the channel's `topic_id` if configured).

## Testing & Related Docs

```bash
uv run pytest tests/test_talos.py tests/test_poll_status.py \
  tests/test_granola_catchup.py tests/test_granola_observability.py tests/test_granola_retries.py \
  tests/test_telegram_document_logging.py tests/test_telegram_pdf.py tests/test_images.py --no-cov
```

- Related docs: [System Architecture](../architecture.md), [Agent & Tools](agent-and-tools.md), [Memory & Dreaming](memory.md), [Storage & Tracing](storage-and-tracing.md).
