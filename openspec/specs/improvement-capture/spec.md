# improvement-capture Specification

## Purpose

Enables a dedicated `improvements` channel in Talos that collects freeform user feedback, correlates it with read-only cross-channel execution traces and recent messages, and persists self-contained Markdown handoff bundles in the vault for external coding agent harnesses.

## Requirements

### Requirement: Improvements tools are restricted to the improvements channel
The system SHALL expose cross-channel diagnostic and bundle-saving tools only to the `improvements` channel and SHALL reject invocations of those tools from any other channel.

#### Scenario: Improvements channel receives diagnostic and capture tools
- **WHEN** an agent turn executes in the `improvements` channel on any supported backend (`openai` or `pi`)
- **THEN** the channel's active toolset includes the read-only cross-channel trace/message lookup tools and the improvement bundle writer tool

#### Scenario: Other channels cannot invoke improvements tools
- **WHEN** an agent turn in any channel other than `improvements` attempts to call an improvements tool
- **THEN** the tool is not advertised in that channel's active toolset
- **AND** direct execution returns a permission error

### Requirement: Read-only cross-channel trace listing
The system SHALL allow the `improvements` channel to list recent execution traces across channels with optional filters for channel name, status, lookback window, and result limit.

#### Scenario: Filter recent traces by target channel and status
- **WHEN** the `improvements` channel queries recent traces with a specific `channel` and `status` filter
- **THEN** the system returns matching trace summaries ordered most-recent-first, including `trace_id`, `channel`, `kind`, `backend`, `model`, `status`, `duration_seconds`, `error_summary`, and `created_at`

#### Scenario: Limit is bounded to protect context window
- **WHEN** the `improvements` channel queries recent traces with an excessive or invalid limit
- **THEN** the system clamps or rejects invalid limits and returns at most the configured maximum number of trace summaries

### Requirement: Read-only trace detail inspection
The system SHALL allow the `improvements` channel to inspect the detailed timeline of a specific trace by `trace_id`, including its metadata, trace events, model calls, and tool call logs.

#### Scenario: Inspect an existing trace
- **WHEN** the `improvements` channel requests details for a valid `trace_id`
- **THEN** the system returns the trace metadata along with its chronological events, model call summaries, and tool call records, bounded and secret-redacted

#### Scenario: Inspect a nonexistent trace
- **WHEN** the `improvements` channel requests details for an unknown `trace_id`
- **THEN** the system returns a clear not-found error without raising an unhandled exception

### Requirement: Read-only cross-channel message lookup with sensitive-channel protection
The system SHALL allow the `improvements` channel to read recent user and assistant messages from other non-sensitive channels to correlate user feedback with prior turns, while protecting sensitive channels from raw content disclosure.

#### Scenario: Read recent messages from a standard channel
- **WHEN** the `improvements` channel requests recent messages for a non-sensitive channel such as `papers`
- **THEN** the system returns the most recent messages (role, content, and timestamp) up to the bounded limit, with secrets redacted

#### Scenario: Sensitive channel messages are protected
- **WHEN** the `improvements` channel requests recent messages for the sensitive `health-food-sport` channel
- **THEN** the system withholds raw message content and returns an explicit redaction notice instead of exposing personal health conversations

### Requirement: Structured Markdown handoff bundle creation in the vault
The system SHALL allow the `improvements` channel to save a self-contained Markdown improvement bundle inside the `Improvements/` directory in the vault so downstream coding agent harnesses can consume it directly while keeping `Agents/Channels/` non-writable.

#### Scenario: Save an improvement bundle with correlated traces
- **WHEN** the `improvements` channel saves an improvement bundle with a title, user feedback summary, optional target channel, and one or more `trace_id` values
- **THEN** the system writes a timestamped, slugged Markdown file under `Improvements/` in the vault
- **AND** the file contains YAML frontmatter (`id`, `title`, `status: open`, `created_at`, `target_channel`, `trace_ids`) and Markdown sections for the user request, context/observations, and attached redacted trace summaries/details
- **AND** the tool returns the vault-relative path of the created bundle

#### Scenario: Save an improvement bundle without associated traces
- **WHEN** the `improvements` channel saves a general feature request with no `trace_id` values
- **THEN** the system writes a valid Markdown bundle with `trace_ids: []` and omits trace log sections cleanly

#### Scenario: Bundle filename collisions are avoided
- **WHEN** two improvement bundles with the same title are saved on the same date
- **THEN** the system disambiguates the filename rather than overwriting an existing bundle
