# agent-memory Specification

## Purpose

Provides a modular, human-editable Obsidian Markdown memory system with global and per-channel scopes, dedicated `memory.toml` configuration, bounded prompt injection, scoped live memory tools across all backends, and hierarchical offline dreaming consolidation.

## Requirements

### Requirement: Dedicated memory TOML configuration
The system SHALL load memory settings at startup from a dedicated `memory.toml` file located next to `config.toml`, disabling memory gracefully when absent and validating all numeric, boolean, string, active-hours, batch-limit, and per-channel policy fields when present.

#### Scenario: Missing memory.toml disables memory cleanly
- **WHEN** `memory.toml` does not exist next to `config.toml`
- **THEN** memory prompt injection, live memory tools, and dreaming remain disabled without error

#### Scenario: Valid memory.toml loads defaults and per-channel overrides
- **WHEN** `memory.toml` is present with `enabled = true` and optional `[channels.<name>]` overrides
- **THEN** channels inherit `default_read_global = true`, `default_write_global = true`, `default_write_channel = true`, and lean injection defaults (`100` lines / `4000` chars per scope) unless overridden

#### Scenario: Invalid memory.toml values are rejected
- **WHEN** `memory.toml` contains invalid values (such as non-positive line/char/batch caps, booleans for integers, negative intervals, malformed active hours, or an unsupported dream provider)
- **THEN** configuration loading fails with a descriptive validation error

### Requirement: Two-layer Obsidian Markdown memory storage and sandbox isolation
The system SHALL store all memory content as Markdown files under the configured vault-relative memory directory (`global.md`, `global/<topic>.md`, `channels/<channel>.md`, and `channels/<channel>/<topic>.md`) using per-scope write locking and atomic file replacement, reading files live from disk on every turn while blocking generic vault file and search tools from accessing that directory. Topic note validation SHALL normalize bare dotless single-level stems (such as `papers-catalog`) to `<stem>.md` across memory tools, while continuing to reject path traversal, directory separators, hidden dotfiles, and non-`.md` extensions.

#### Scenario: Generic vault tools cannot access memory files
- **WHEN** an agent calls `read_file`, `write_file`, `edit_file`, `append_file`, `list_files`, or `search_vault` targeting paths inside the configured memory directory
- **THEN** the operation is denied or omitted from results while files remain directly accessible to humans in Obsidian

#### Scenario: Bare topic stem normalizes to .md
- **WHEN** a memory tool supplies a valid bare dotless stem (such as `papers-catalog`)
- **THEN** validation normalizes it to `papers-catalog.md` and resolves that topic note inside the scope directory

#### Scenario: Topic note names are strictly confined to their scope directory
- **WHEN** a memory operation supplies a topic name containing path traversal, directory separators, hidden prefixes, or non-`.md` extensions (such as `.txt` or `.json`)
- **THEN** the operation is rejected with a validation error without touching the filesystem

#### Scenario: Manual Obsidian edits take effect on the next turn
- **WHEN** a user edits `global.md` or `channels/<channel>.md` directly in Obsidian while Talos is running
- **THEN** the next agent turn reads the updated file contents from disk without restarting Talos

### Requirement: Bounded prompt injection with topic directory and non-prescriptive guidance
The system SHALL inject the global index (`global.md`, when `read_global` is enabled) and channel index (`channels/<channel>.md`) into each agent turn's runtime context capped by configured line and character budgets, accompanied by a one-line listing of existing topic note filenames for each scope and concise non-prescriptive memory guidance.

#### Scenario: Index files and topic listings are injected cleanly
- **WHEN** memory is enabled and `global.md`, `channels/<channel>.md`, and topic notes exist within configured limits
- **THEN** both index sections, their available topic note filename lists, and concise memory guidance appear in runtime context

#### Scenario: Oversized index files are bounded with a truncation notice
- **WHEN** an index file exceeds the configured line or character budget
- **THEN** only the bounded prefix is injected, followed by a notice indicating truncation so details can be demoted into linked topic notes

#### Scenario: Global memory injection respects per-channel read_global policy
- **WHEN** a channel configures `read_global = false` in `memory.toml`
- **THEN** `global.md` and global topic listings are omitted from that channel's runtime context

### Requirement: Scoped live memory tools across all agent backends
The system SHALL expose scoped memory tools (`memory_list`, `memory_read`, `memory_append`, `memory_edit`, `memory_write`, `memory_delete`) to enabled channels across all supported backends (`openai` and `pi`), enforcing per-channel permissions and protecting existing index files from accidental full-file overwrite during live turns.

#### Scenario: Live turns append, edit, and manage topic notes safely
- **WHEN** a channel with write permission invokes `memory_append` on an index or topic note, or `memory_edit` / `memory_write` / `memory_delete` on a topic note
- **THEN** `memory_append` adds a date-stamped entry safely, concurrent writes across channels are serialized atomically, and `memory_write` cannot overwrite a non-empty index file during live turns (directing the agent to use `memory_append` or `memory_edit`)

#### Scenario: Cross-channel memory isolation and index deletion protection
- **WHEN** a channel invokes any memory tool
- **THEN** it can never access another channel's memory files, and `memory_delete` rejects attempts to delete the scope's index file

#### Scenario: Global write permission is enforced per channel
- **WHEN** a channel with `write_global = false` attempts `memory_append`, `memory_write`, `memory_edit`, or `memory_delete` with `scope = "global"`
- **THEN** the tool returns a permission error and leaves global memory untouched

### Requirement: Hierarchical offline Channel and Global Dreaming
The system SHALL provide an offline dreaming process using an OpenAI-compatible API model configured under `[dream]` in `memory.toml` (inheriting `[agent].model` and `[agent].base_url` from `config.toml` when omitted) where Channel Dreams review bounded batches of new `talos.db` transcripts since `last_message_id` and Global Dreams review curated `channels/<channel>.md` index files whenever their combined SHA-256 hash (`last_input_hash`) changes.

#### Scenario: Channel dream processes bounded transcript batches and advances watermark
- **WHEN** a channel dream runs with new messages newer than `last_message_id`
- **THEN** it processes at most `max_messages_per_dream` messages and `max_transcript_chars` characters in chronological order, runs within `max_steps` using scoped memory tools and read-only history search, and advances `last_message_id` to the last message included in that batch

#### Scenario: New channel cursor seeds safely without historical flood
- **WHEN** a channel has no row in `memory_dream_state` and a scheduled channel dream checks it
- **THEN** the cursor is initialized to the channel's current latest message ID without overflowing context on historical backlogs (unless explicit backfill is requested)

#### Scenario: Global dream detects curated channel memory changes by SHA-256 hash
- **WHEN** a global dream runs
- **THEN** it computes a SHA-256 hash over `channels/<channel>.md` for channels with `write_global = true` and `dream_enabled = true`; if unchanged from `last_input_hash` it skips with zero model calls, otherwise it runs as a single serialized writer over `global.md` and `global/*.md` and saves the new hash on success

#### Scenario: Concurrent Obsidian edits are protected from silent overwrite
- **WHEN** a memory file's on-disk SHA-256 hash changes between the start of a dreaming pass and a write attempt
- **THEN** the conflicting write is skipped, the dream records a conflict status, and the human's Obsidian edits remain intact

#### Scenario: Sensitive channel dream preserves existing trace redaction
- **WHEN** a channel dream runs for `health-food-sport`
- **THEN** dream model calls and trace records follow the same redaction rules as live turns for that channel

### Requirement: Dreaming triggers via schedule, Telegram, non-blocking epoch reset, and CLI
The system SHALL support triggering dreaming via a background schedule in the service (`interval_hours`, `active_hours`, `min_new_messages`), Telegram `/dream` commands (current channel or `/dream global`), a non-blocking background hook on `/new` when `run_on_new_epoch = true`, and CLI subcommands (`talos memory dream` and `talos memory status`).

#### Scenario: Scheduled dream respects active hours, interval, and minimum new messages
- **WHEN** the background dream loop ticks inside `active_hours` and a channel has at least `min_new_messages` since `last_message_id` and `interval_hours` has elapsed
- **THEN** the channel dream runs serialized with that channel's live turns (followed by a hash-checked global dream if eligible); otherwise it skips without calling the model

#### Scenario: Non-blocking epoch reset dream
- **WHEN** `run_on_new_epoch = true` and a user runs `/new` in Telegram
- **THEN** `/new` increments the epoch and replies immediately while scheduling the channel dream asynchronously in the background

#### Scenario: Manual Telegram and CLI triggers run on demand
- **WHEN** the user sends `/dream` or `/dream global` in Telegram, or runs `talos memory dream` / `talos memory status` from the CLI
- **THEN** the requested dream pass executes (or status is reported) with a concise summary of outcome and watermark/hash state

### Requirement: Dream exhaustion preserves retry state
The system SHALL report dream step exhaustion and retain the previous watermark and memory state until a complete pass succeeds.

#### Scenario: Step budget exhausted
- **WHEN** a dream reaches its step budget before completion
- **THEN** its staged memory edits are not committed and its input watermark does not advance
- **AND** its status identifies step exhaustion for review

#### Scenario: Later dream succeeds
- **WHEN** a later dream completes successfully
- **THEN** the system advances the watermark only for the input included in that successful pass

### Requirement: Exhausted channel dreams retry smaller batches
The system SHALL reduce the chronological input batch after step exhaustion and retain that reduction across scheduled retries until progress succeeds. A retry SHALL respect the current configured maximum.

#### Scenario: Multi-message batch exhausts its budget
- **WHEN** a channel dream exhausts its step budget on more than one message
- **THEN** the next retry uses a smaller nonempty prefix and leaves the watermark unchanged until that prefix succeeds

#### Scenario: Single message cannot complete
- **WHEN** a one-message batch exhausts its step budget
- **THEN** the system reports a blocked item without skipping it or repeatedly running an identical scheduled attempt

#### Scenario: Operator lowers the configured limit
- **WHEN** the configured message limit is lower than the saved retry cap
- **THEN** the next batch starts at the existing watermark and uses at most the configured number of messages

### Requirement: Oversized messages are processed in sections
The system SHALL process an oversized message as bounded consecutive sections and advance its watermark only after every section succeeds.

#### Scenario: A section fails
- **WHEN** any section fails or exhausts its step budget
- **THEN** no edits from that message are committed and its watermark remains unchanged

#### Scenario: All sections succeed
- **WHEN** every section completes
- **THEN** the system commits the staged edits through a durable recovery journal before advancing the watermark past that message

### Requirement: Interrupted dream commits recover safely
The system SHALL durably journal a dream's file changes and intended watermark before applying them, and SHALL resolve any pending commit before another dream or Talos memory write for that scope.

#### Scenario: Process stops during file updates
- **WHEN** Talos restarts after applying some but not all journaled changes
- **THEN** it resumes the pending commit without rerunning the model
- **AND** it advances the watermark only after all intended file changes are verified

#### Scenario: Manual edit conflicts with recovery
- **WHEN** a journaled file differs from both its expected prior state and intended new state
- **THEN** recovery stops, preserves the manual edit, and reports a conflict without advancing the watermark

#### Scenario: Journal and watermark update completes
- **WHEN** all journaled file changes are verified
- **THEN** the watermark update and journal completion are recorded together

#### Scenario: Sensitive journal content
- **WHEN** a journal contains sensitive memory content
- **THEN** Talos does not expose that content in logs or diagnostics and removes completed journal payloads

### Requirement: Dream step budgeting and final wrap-up turn
Offline memory dreaming SHALL default to `max_steps = 16`, communicate the step budget in the dream prompt, and issue a wrap-up nudge before declaring step exhaustion when the model is still issuing tool calls near the budget limit.

#### Scenario: Default dream step budget accommodates reasoning and verification
- **WHEN** `memory.toml` omits `max_steps` under `[dream]`
- **THEN** `DreamConfig.max_steps` defaults to `16`

#### Scenario: Penultimate and final steps guide clean commit without unbounded exploration
- **WHEN** a dream section reaches its penultimate and final allowed steps
- **THEN** the runner omits read-only exploration tools (`search_history`) on the penultimate step to allow final memory writes, and omits tools on the final step so the model returns a one-sentence completion summary and commits the overlay

#### Scenario: Exhausted dream still preserves retry and watermark safety
- **WHEN** a dream still requests tool calls after the final allowed step
- **THEN** the runner records `"Dream step limit reached."`, leaves the overlay uncommitted, and retains existing batch-reduction and blocked-message semantics

### Requirement: Dream tool and per-step trace telemetry
Offline memory dreaming SHALL log every executed tool call to `tool_logs` with `trace_id`, `is_error`, and `duration_ms`, and SHALL record each `trace_events` row with the millisecond-precision timestamp captured when that step occurred rather than a single batch timestamp at trace exit.

#### Scenario: Dream tool calls appear in tool_logs
- **WHEN** a channel or global dream executes `memory_*` tools or `search_history`
- **THEN** each invocation writes a `tool_logs` row correlated to the dream's `trace_id` with its tool name, arguments, result preview, error flag (`is_error`), and measured `duration_ms`

#### Scenario: Dream trace events preserve per-step timestamps
- **WHEN** a multi-step dream emits multiple `model_request` and `model_response` events
- **THEN** each event persists the timestamp recorded when that step was emitted so per-step durations can be inspected in trace timelines
