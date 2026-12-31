# Talos

[![CI](https://github.com/elacosse/talos-pub/actions/workflows/ci.yml/badge.svg)](https://github.com/elacosse/talos-pub/actions/workflows/ci.yml)

In the *Argonautica*, Talos is a bronze automaton forged by Hephaestus to walk the perimeter of Crete three times a day. He has a narrow brief, a fixed territory, and one piece of anatomy any systems engineer can appreciate: a single vein running from neck to heel, plugged at the ankle by a bronze nail. Pull the nail and he stops.

If you spend your working life in plain text—git repositories, Obsidian vaults, Zotero libraries, local scripts—using a mainstream AI assistant feels strangely backwards. Your notes live on your disk, yet your conversations about them evaporate into a vendor's web app. Your "memory" is a hidden table you cannot `grep`, diff, or edit. Every domain of your life—health logs, research papers, meeting notes, half-finished tasks—gets dumped into one chat history with no permission boundaries and no way to inspect why the model did something weird ten minutes ago. Worse, the moment you want to run sensitive context on a local model sitting on your own GPU, you are back to gluing scripts together by hand.

Talos is built for people who want their personal agent to behave like local infrastructure instead of a rented chat tab. It is a single-user Python daemon (`talos serve`) that connects Telegram to an Obsidian vault, backed by a local SQLite database (`talos.db`). Your Markdown files stay the source of truth (Talos does not itself sync the vault between devices). Every topic gets its own fenced channel, instructions, and folder permissions. Memory is just Markdown on disk. The core service opens zero listening TCP ports, records full execution traces for every turn, and talks just as easily to Ollama, `llama.cpp`, vLLM, LM Studio, or OpenRouter as to OpenAI.

## What it does

- **Scoped Telegram channels:** Routes messages via forum topics or dedicated per-channel bots to isolated channels, each with its own `SYSTEM.md`, skills, folder exclusions (`VaultSandbox`), and conversation history. Voice notes are transcribed via OpenAI or local `faster-whisper`; `/new` starts a fresh context window while earlier messages remain searchable in SQLite.
- **Cloud APIs or local weights:** Supports the OpenAI Responses API (`openai`), native Chat Completions (`openai-compat`) for Ollama, `llama.cpp`, vLLM, LM Studio, OpenRouter, or LiteLLM, and the local `pi` backend—with per-channel model overrides.
- **Plain-text memory and offline dreaming:** Maintains Global and Per-Channel Markdown memory files under `Agents/Memory/` read live on every turn, with policy-gated memory tools and background consolidation ("dreaming") passes protected by SHA-256 optimistic concurrency and crash-recovery journals.
- **Integrations without cross-channel leaks:** Polls Granola meeting notes into Markdown with conflict protection; syncs Zotero group libraries and runs multi-provider PDF analysis ([paper workflow](docs/paper-pdf-workflow.md)); ingests Apple Health batches from the iOS companion app into a bounded read-only health context and private dashboard ([iPhone app setup](ios/README.md), [health context](docs/health-context.md), [private dashboard](docs/health-dashboard.md)); connects to Google Workspace MCP services with read-only enforcement and Telegram inline-button approvals; and supports per-channel scheduled heartbeats.
- **Observability and self-improvement:** Logs correlated per-turn traces across SQLite tables (`talos traces`), ships a standalone read-only observability dashboard (`talos_observability`), supports an `improvements` channel that packages traces into Markdown handoff bundles for coding agents, and includes a synthetic evaluation suite (`evals/`).

Telegram photos are saved in the configured vault attachment directory. Up to four recent JPEG photos (at most 10 MiB each) can be included in a request until `/new`; older or unavailable photos are marked unavailable. Image bytes are not stored in the conversation database. Photo input requires a compatible model and is supported by the `openai`, `openai-compat`, and `pi` backends. Photos sent as documents are not supported.

## Setup and first conversation

These steps run Talos from a checkout with one Telegram bot and one channel. Granola, Zotero, Health and local backends are optional.

### 1. Prepare the environment

Install [uv](https://docs.astral.sh/uv/) version 0.12.1 or newer and Python 3.11 or newer (below 4.0). Create an Obsidian vault, choose an existing local vault, or start from the included [model vault](model-vault/README.md). Configure Obsidian Sync separately if you want it synced; avoid placing the same vault in iCloud Drive and Obsidian Sync at the same time.

```bash
git clone https://github.com/elacosse/talos-pub.git
cd talos-pub
uv sync --all-extras --dev
cp .env.example .env
```

Edit `.env` and set `OPENAI_API_KEY` and `TELEGRAM_BOT_TOKEN`. Create the Telegram bot with [BotFather](https://t.me/BotFather); keep its token private. Remove or replace example values for integrations you are not using. The Talos CLI loads `.env`; environment variables already set in the process take precedence. Keep this file and the SQLite database private.

### 2. Initialize and configure Talos

```bash
uv run talos init --vault /absolute/path/to/your/vault
```

This creates `config/config.toml` if it does not exist and creates the configured channel and skill directories in the vault. It does **not** overwrite an existing configuration: if one already exists, check `[vault].path` before continuing. Edit `config/config.toml` and set `[agent].model` to a model available to your provider, or switch `[agent].backend` to `"openai-compat"` with `base_url` (and optional `api_key_env`) for Ollama, `llama.cpp`, vLLM, LM Studio, OpenRouter, or LiteLLM. The default `openai` backend requires `OPENAI_API_KEY`; unauthenticated local servers do not.

For a minimal setup, set `poll_interval_minutes = 0` in both `[granola]` and `[zotero]`; enable them later if desired. The generated `[telegram].allowed_user_id` is `0`, which rejects normal messages until you set your ID.

### 3. Find your Telegram IDs

Start the service from the checkout:

```bash
uv run talos serve
```

Open a private conversation with the bot, or add it to a Telegram forum group and open the topic you want to use. Send `/id` there. Talos replies with the user, chat and topic IDs even before an allowed user is configured. Stop the service with Ctrl-C and put your **User ID** in `[telegram].allowed_user_id` and your **Chat ID** in `[telegram].chat_id` in `config/config.toml`. The chat ID is used for scheduled heartbeats; normal replies go to the incoming chat. Only the configured user can use the agent.

### 4. Create a channel and start chatting

For a private bot with one channel, omit `--topic-id`:

```bash
uv run talos channel add personal --title "Personal"
uv run talos channel list
```

For a forum topic, pass the topic ID returned by `/id`, for example `--topic-id 45`. For multiple private bots, set a distinct `bot_token_env` in each channel's `channel.yaml` and add the named tokens to `.env`; see [config/channel.example.yaml](config/channel.example.yaml). Re-running `channel add` for an existing name overwrites its `channel.yaml`, so edit that file directly afterward.

Write the channel's instructions in `<vault>/Agents/Channels/personal/SYSTEM.md`. Optionally create a skill with `uv run talos skill add examen --description "Guided reflection"`, edit its `SKILL.md`, and list `examen` under `skills` in the channel's `channel.yaml`.

Restart `uv run talos serve`, then send a message to the bot or configured topic. Use `/new` to start a fresh context. If there is no reply, check the allowed user ID, topic or dedicated bot mapping, token, model credentials and service logs. `uv run talos status` reports integration polling status, while `uv run talos traces list` helps inspect agent turns.

Keep Talos running for Telegram polling and scheduled work. Configuration and relative database paths depend on the working directory; use `--config /path/to/config.toml` when appropriate, and arrange for a stable working directory and environment when running it as a service.

## Optional integrations

**Granola:** Set `GRANOLA_API_KEY` in `.env`, run `uv run talos granola folders`, and configure `[granola]` with the desired `allowed_folder_ids`, `save_folder` and polling interval. `uv run talos granola sync` also imports notes on demand. Restart the service after changing its environment or config.

**Zotero:** Set `ZOTERO_API_KEY`, add `zotero_group_id` to a channel, and set a positive `[zotero].poll_interval_minutes`. Paper inspection may need additional host tools and model capabilities; see the [paper workflow](docs/paper-pdf-workflow.md).

**Apple Health:** Follow the [iPhone setup](ios/README.md) and run `python -m talos.health.receiver` behind Tailscale Serve for direct iOS sync. The [dashboard guide](docs/health-dashboard.md) describes its separate private-access requirements.

**Backends and transcription:** Select `openai` (Responses API), `openai-compat` (any Chat Completions server such as Ollama, `llama.cpp`, vLLM, LM Studio, OpenRouter, or LiteLLM), or `pi` (local Pi CLI) in `[agent]` or per-channel configuration. Voice notes are transcribed via OpenAI or optional local `faster-whisper` (`backend = "local"`, installed separately). See [agent architecture](docs/agent-architecture.md).

## Architecture and access

`src/talos/service.py` handles Telegram and background polling; `agent.py` coordinates model turns; `config.py` manages configuration; `vault.py` provides sandboxed vault tools; `conversation_store.py` stores history and traces; and `cli.py` provides the command line. Each channel loads its own `SYSTEM.md` and selected skills. Vault tools use vault-relative paths, honor configured `ignore_folders` and channel `exclude_folders`, and protect channel, skill and prompt configuration from agent writes. For full system architecture and per-component implementation guides, see the [developer documentation](docs/dev/README.md).

**Incoming network connections:** `talos serve` itself opens no listening TCP ports—it is outbound-only (Telegram long-polling, Granola/Zotero polling, and model API calls). Only the standalone, loopback-only companion HTTP services accept incoming connections (typically behind Tailscale Serve): the **Health Ingestion Receiver** (`127.0.0.1:8767`, bearer token), the **Health Dashboard** (`127.0.0.1:8768`, `Tailscale-User-Login`), and the **Observability Dashboard** (`127.0.0.1:8769`, optional `Tailscale-User-Login`), plus an optional self-hosted local LLM server (for example on `127.0.0.1:8000` or `127.0.0.1:11434`) when using `openai-compat` or `pi`. See [Services Accepting Incoming Connections](docs/dev/architecture.md#services-accepting-incoming-connections) for details.

## Configuration Reference

### `config/config.toml` (see [`config/config.example.toml`](config/config.example.toml))

Set `timezone` to an IANA timezone name and restart Talos after changing it. The setting applies to the Talos service, not the host system; omit it to use the system timezone.

```toml
# IANA timezone used by Talos; omit to use the system timezone.
timezone = "UTC"

[storage]
db_path = "talos.db"

[vault]
path = "/absolute/path/to/your/vault"
channels_dir = "Agents/Channels"
skills_dir = "Agents/Skills"
attachments_dir = "DataLake/imgs"

[agent]
# Options: "openai" | "openai-compat" | "pi"
backend = "openai"
model = "gpt-4o"
# base_url = "http://127.0.0.1:11434/v1"
# api_key_env = "OPENROUTER_API_KEY"

[transcription]
# Options: "openai" | "local" (faster-whisper)
backend = "openai"
model = "gpt-4o-mini-transcribe"
device = "auto"

[telegram]
allowed_user_id = 123456789
chat_id = -1001234567890

[granola]
# Polling interval in minutes; 0 disables polling.
poll_interval_minutes = 5
allowed_folder_ids = []
save_folder = "Granola"

[zotero]
# Polling interval in minutes; 0 disables polling.
poll_interval_minutes = 360

[logging]
trace_retention_days = 30
# pi_session_dir = "pi-sessions"
openai_store = false
```

Granola and Zotero poll immediately at startup and then at their configured intervals; set an interval to `0` to disable that poller. Restart Talos after changing either interval. Zotero polls the groups configured on channels, matches paper notes by `zotero_key`, and updates a marked section while preserving the rest of each note. Missing papers are created under `Papers/Zotero/`. Zotero-hosted attachments are saved under `DataLake/Papers/Zotero/`; external and local links remain links. Deleted Zotero items do not delete vault files.

Tag an imported URL attachment `talos:link-only` in Zotero to retain its HTTPS source link without requiring a stored attachment. Talos labels it as link-only in the vault. An absent or invalid HTTPS source remains a sync error; untagged attachments continue to be downloaded as before.

Run `talos status` from the Talos working directory to see polling health and meeting notes requiring review. Granola catch-up preserves notes that have changed since Talos last wrote them; existing notes with no recorded baseline are also preserved when they differ. A conflict is retried when its file changes or is removed. Status stores only timestamps, counts, error categories and conflict paths. Zotero's incremental sync also caches item metadata and note content in the Talos SQLite database; protect and back up that database like the vault. Granola counts are newly synced notes; Zotero counts are cached library items.

If Granola omits a folder membership, Talos retains the existing note's folder label. After fixing the cause of a conflict, run `talos granola retry-conflict 'Granola/note.md'` to recheck it at the next poll. This command does not change the note or bypass conflict protection.

### Using a different inference server

Talos supports three `[agent]` backends:

- `openai`: OpenAI Responses API (`/v1/responses`), using `OPENAI_API_KEY`.
- `openai-compat`: Native Python Chat Completions (`/v1/chat/completions`) for any OpenAI-compatible server — no extra CLI required.
- `pi`: External Pi CLI against an OpenAI-compatible server.

When `base_url` is set without `api_key_env`, Talos uses `OPENAI_API_KEY` if present or `"local"` for unauthenticated local servers. Set `api_key_env` to read a provider-specific key from `.env`.

| Server | `backend` | `base_url` | `api_key_env` |
| --- | --- | --- | --- |
| **Ollama** | `"openai-compat"` | `"http://127.0.0.1:11434/v1"` | *(omit)* |
| **llama.cpp** (`llama-server`) | `"openai-compat"` | `"http://127.0.0.1:8080/v1"` | *(omit)* |
| **vLLM** | `"openai-compat"` | `"http://127.0.0.1:8000/v1"` | *(omit or custom)* |
| **LM Studio** | `"openai-compat"` | `"http://127.0.0.1:1234/v1"` | *(omit)* |
| **OpenRouter** | `"openai-compat"` | `"https://openrouter.ai/api/v1"` | `"OPENROUTER_API_KEY"` |
| **LiteLLM Proxy** | `"openai-compat"` | `"http://127.0.0.1:4000/v1"` | `"LITELLM_API_KEY"` |

Example for Ollama:

```toml
[agent]
backend = "openai-compat"
model = "qwen2.5:14b"
base_url = "http://127.0.0.1:11434/v1"
```

Example for OpenRouter (with `OPENROUTER_API_KEY` in `.env`):

```toml
[agent]
backend = "openai-compat"
model = "anthropic/claude-sonnet-4"
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"
```

### Local OpenAI-compatible server (`pi` backend)

Set Talos's `[agent]` configuration to `backend = "pi"`, `base_url = "http://127.0.0.1:8000/v1"`, and the exact `model` ID returned by `/v1/models`. Restart Talos after changing its configuration. Channel-specific model overrides must also match a model served at that endpoint.

To use Pi with an OpenAI-compatible server, set `backend = "pi"` and keep `base_url` and `model` configured (plus optional `api_key_env` for authenticated endpoints). Talos starts Pi with its built-in tools disabled and exposes the channel's Talos tools through a per-turn extension. Pi must be installed for the Talos service user. The integration advertises a 131,072-token context window and an output limit of 16,384 tokens for Zotero-enabled channels or 8,192 for other channels. Photos and PDF page images are supported. Zotero-enabled channels report page coverage but remain provisional because supplying pages does not verify the model's interpretation. Pi requires `base_url` and `model`; if either is missing, Talos reports a configuration error and does not start Pi.

`[vault] ignore_folders` and channel `exclude_folders` restrict the vault paths exposed through Talos tools. Agent configuration and skill files are protected from agent writes. Direct CLI backends may have their own filesystem access and should be isolated separately.

### `<vault>/Agents/Channels/<name>/channel.yaml`

See [config/channel.example.yaml](config/channel.example.yaml) for all channel options and their defaults.

```yaml
title: "Health & Sport"
topic_id: 45
# Maximum model rounds with tools per user request (default: 8; range: 1–100).
max_tool_steps: 20
# Number of recent messages from the current epoch included in each prompt (default: 20; range: 0–200).
# Bounds prompt injection only; full chat history remains stored and searchable via search_history.
history_messages: 20
# bot_token_env: "TELEGRAM_HEALTH_BOT_TOKEN"

skills:
  - "examen"
```

For Pi, `pi_context_window`, `pi_max_output_tokens`, and `pi_timeout_seconds` can be set per channel. They configure the Pi client and must fit the model server; output tokens must be smaller than the context window. Use `agent_backend` (`openai`, `openai-compat`, or `pi`) and `agent_model` for a per-channel model override. See the example file for the values.

For separate paper analysis, set `paper_analysis_provider` to `openai` (the default), `google`, or `anthropic`, and set `paper_analysis_model` to a PDF-capable model from that provider. OpenAI uses `PAPER_ANALYSIS_API_KEY` or `OPENAI_API_KEY`; Google uses `GEMINI_API_KEY` or `GOOGLE_API_KEY`; Anthropic uses `ANTHROPIC_API_KEY`. Set credentials in the service environment, not channel YAML. `paper_analysis_reasoning` is optional: Google accepts `minimal`, `low`, `medium`, or `high`; Anthropic accepts `low`, `medium`, `high`, `xhigh`, or `max`. Model support varies by provider and model. Completed paper jobs reuse their existing analysis even if the provider or model changes. Google inline PDF requests are subject to its request-size limits.

For `openai` and `openai-compat` requests, `max_tool_steps` caps model rounds with tools, and Talos makes one final model call without tools to report the outcome. Heartbeats retain their separate limit.

---

## Memory System (`config/memory.toml`)

Talos includes a modular Global + Per-Channel Obsidian Markdown memory system configured via a dedicated `memory.toml` file placed next to `config.toml` (by default `config/memory.toml`; see [`config/memory.example.toml`](config/memory.example.toml)). If `memory.toml` is absent, memory stays disabled. Omitting `model` and `base_url` under `[dream]` inherits `[agent]` from `config.toml`.

- **Vault layout (human-editable in Obsidian):**
  - `Agents/Memory/global.md` + `Agents/Memory/global/<topic>.md`
  - `Agents/Memory/channels/<channel>.md` + `Agents/Memory/channels/<channel>/<topic>.md`
  - `Agents/Memory/` is hidden from generic vault file/search tools; agents access memory strictly through scoped memory tools (`memory_list`, `memory_read`, `memory_append`, `memory_edit`, `memory_write`, `memory_delete`).
  - `memory.toml` is loaded at startup; `.md` memory files are read live from disk on every turn so Obsidian edits take effect immediately.
- **Prompt injection:** Pre-loads bounded Global and Channel index files (default `100` lines / `4,000` chars per scope) plus a 1-line `Topic notes:` directory listing per scope.
- **Offline Dreaming:**
  - **Channel Dream** reviews bounded batches of new `talos.db` transcripts since `last_message_id` (`max_messages_per_dream`, `max_transcript_chars`), verifies/corrects notes, and demotes bulky details into linked topic notes.
  - **Global Dream** checks a SHA-256 fingerprint across eligible `channels/<channel>.md` files and runs a single serialized pass when changes are detected.
  - Concurrent Obsidian edits are protected via SHA-256 optimistic concurrency checks; only operational dream cursors/hashes live in SQLite (`memory_dream_state`).
- **Triggers:** Background schedule (`interval_hours`, `active_hours`, `min_new_messages`), Telegram `/dream` (or `/dream global`), optional non-blocking `/new` hook (`run_on_new_epoch = true`), and CLI (`talos memory dream`, `talos memory status`).

---

## Agent Observability & What Gets Logged

Talos records correlated, per-turn execution traces in `talos.db` (WAL mode) so both humans and coding agents can diagnose failures, tool errors, token usage, and model reasoning in one command.

### What Gets Logged

Every turn (`AgentRunner.run_turn` and `run_heartbeat`) generates a `trace_id` that links all records across four SQLite tables:

- **`traces` (turn summary):** `trace_id`, `channel`, `kind` (`turn` or `heartbeat`), `backend`, `model`, `status` (`completed`, `error`, `blocked`, or `step_limit`), `error_summary`, `duration_seconds`, optional `session_path`, and timestamps. Turns that fail before calling a model (e.g., attachment rejections or blocked paper jobs) still create a `traces` row.
- **`trace_events` (chronological step timeline):** Ordered events `(seq, kind, payload_json)` for `user_prompt`, backend steps, tool executions/rejections, `stderr`, and `final_reply`:
  - **Pi (`--mode json`):** `pi_stdout` retains decoded output and `pi_raw_event` retains parsed JSONL events. A `pi_decode_error` event contains the encoding, byte position, reason, and base64-encoded stdout and stderr; `pi_timeout_output` preserves partial byte streams on timeout. Decode `stdout_base64` or `stderr_base64` with Python's `base64.b64decode` after loading the event payload. Selected events include `pi_session`, `pi_message_end`, `pi_tool_execution_start`, `pi_tool_execution_end`, `tool_rejected`, and `stderr`. When `[logging].pi_session_dir` is set, Pi also writes native `.jsonl` session transcripts compatible with `pi --export`.
  - **OpenAI / OpenAI-compatible (`OpenAIBackend` and memory dreams):** `model_request` and `model_response` capture per-step request and response snapshots. The agent backend also records `openai_step` telemetry, `openai_tool` calls/outputs, and `error` events. Paper analysis records its model calls separately.
- **`model_calls`:** Per-turn and per-paper-analysis (`paper_analysis`) summaries with `trace_id`, `request_json` (including `system_prompt` and OpenAI telemetry), `response_text`, `status`, and `duration_seconds`.
- **`tool_logs`:** Every tool invocation (including `ToolBroker` rejections, `PaperSession` tools, `view_photo`, and `analyze_paper`) with `trace_id`, `args_json`, `result_preview`, `is_error`, and `duration_ms`.

#### Logging & retention
Logs are stored without channel-specific redaction or payload truncation, including sensitive content and credentials. All channels use the same optional Pi session directory. Traces and expired session files are pruned according to `[logging].trace_retention_days` (default `30`; `<= 0` disables automatic pruning).

### Inspecting & Pruning Traces (`talos traces`)

`talos traces list` and `show` open `talos.db` in read-only mode so they never create an empty DB or block `talos serve`:

```bash
# List the 10 most recent failed turns
talos traces list --config /etc/talos/config.toml --status error --limit 10

# Filter by channel, backend, or time window (30m, 12h, 7d, or ISO-8601) and emit JSON
talos traces list --db /path/to/talos.db --channel papers --since 24h --json

# Inspect a full chronological timeline (use --full to disable display truncation)
talos traces show <trace_id> --db /path/to/talos.db --full

# Dry-run or execute retention pruning
talos traces prune --config /etc/talos/config.toml --days 30 --dry-run --json
```

### Improvements Channel

Create an `improvements` channel (`Agents/Channels/improvements/`) to collect freeform feedback in Telegram, correlate it with recent cross-channel traces and messages, and save self-contained Markdown handoff bundles under `Improvements/` in the vault for external coding agents (Claude Code, `agy`, Codex). See [improvements channel](docs/improvements-channel.md) for the full tool reference and privacy rules.

Only the `improvements` channel receives these four tools:
- `list_recent_traces`: filter recent traces by `channel`, `status`, `since_hours`, and `limit`.
- `get_trace_detail`: inspect complete events, model calls, and tool logs for a `trace_id`.
- `get_channel_messages`: read recent messages from any channel.
- `save_improvement_bundle`: write a timestamped, collision-safe Markdown ticket under `Improvements/YYYY-MM-DD-<slug>.md` with YAML frontmatter and embedded trace details.

Example `Agents/Channels/improvements/channel.yaml`:

```yaml
title: "Improvements"
topic_id: 99
max_tool_steps: 15
```

Example `Agents/Channels/improvements/SYSTEM.md`:

```markdown
You manage the Talos improvements inbox. When the user reports a bug, friction point, or feature idea:
1. If it relates to another channel or recent failure, use `list_recent_traces`, `get_trace_detail`, and `get_channel_messages` to gather concrete evidence.
2. Call `save_improvement_bundle` with a clear title, the user's feedback, any relevant observations, the target channel, and matching `trace_ids`.
3. Reply concisely with the saved vault path and a short summary of what was captured.
```

---

## Development

Run the full lint, type-check, spell-check, and test suite (100% branch coverage required):

```bash
make check
```

### Model Evaluations

Talos includes a TOML-driven, synthetic-only evaluation suite (`evals/` + `devtools/talos_eval.py`) for comparing local or remote models across streaming speed, Talos agent workflows, and vision/PDF checks before live cutovers. See [model evaluations](docs/evaluations.md) and [evals/README.md](evals/README.md).

### Bot instructions and operational prompts

A channel's `SYSTEM.md` contains its system instructions, and `channel.yaml` selects its skills. Runtime model instructions and tool descriptions are read from `Agents/Prompts/operational.yaml` in the vault (the `Prompts` directory is beside the configured channels directory). A channel may override top-level entries in its own `PROMPTS.yaml`. Changes are read on subsequent requests without restarting the service.

The operational configuration is a YAML mapping with `step_limit`, `pdf_inspection`, `heartbeat`, `photo_unavailable`, and `tools` entries. The `tools` mapping is keyed by tool name; each entry can contain `description` and a `parameters` mapping of argument names to descriptions. A channel-level `tools` entry replaces the shared mapping. Configure these entries before enabling the corresponding feature: without `pdf_inspection`, PDF inspection fails; without `step_limit`, the bot reports that the limit was reached without requesting a model summary; without `heartbeat`, scheduled check-ins are skipped. A missing tool description leaves the tool available without that description. Prompt files must be edited outside the agent's vault tools.
