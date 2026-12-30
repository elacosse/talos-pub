# google-workspace-mcp Specification

## Purpose

Provides a host-side, multi-service Google Workspace MCP broker that exposes dynamically discovered Google Workspace tools to opted-in channels with shared OAuth credential isolation, per-service read-only enforcement, uniform untrusted-content framing, and user-controlled Google approval handling.

## Requirements

### Requirement: Global and per-channel Google Workspace service opt-in
The system SHALL configure Google Workspace MCP globally under `[google_mcp]` (including `enabled`, `credentials_dir`, `services`, `readonly`, `approval_ttl_minutes`, `timeout_seconds`, and optional per-service overrides) and per channel via `google_mcp` service lists in `channel.yaml`. A channel SHALL receive tools only for services enabled both globally and in that channel's configuration, and SHALL reject invocations for any other service with a permission error.

#### Scenario: Channel opts into a globally enabled service
- **WHEN** `[google_mcp].enabled` is true, `services` includes `calendar` and `gmail`, and a channel lists `google_mcp: [gmail]`
- **THEN** that channel's tool set includes only `gmail` tools and excludes `calendar` tools

#### Scenario: Channel attempts to invoke a service not enabled for it
- **WHEN** a channel without `gmail` in its `google_mcp` list attempts to invoke a `gmail` tool
- **THEN** the system rejects the call with a permission error and sends no request to Google

#### Scenario: Unknown service name in configuration
- **WHEN** `[google_mcp].services`, `[google_mcp].service_overrides`, or a channel's `google_mcp` list contains an unrecognized service name
- **THEN** configuration loading fails fast with a clear validation error

### Requirement: Dynamic MCP tool discovery per service
The system SHALL discover available tools for each enabled service from its Google MCP endpoint using MCP `tools/list`, cache the discovered definitions in memory, and expose each tool to opted-in channels under a deterministic service-prefixed name (`gws_<service>__<tool>`).

#### Scenario: Channel discovers tools for enabled services
- **WHEN** an agent turn builds active tools for a channel with `calendar` and `gmail` enabled
- **THEN** the host fetches (or reuses cached) `tools/list` schemas for those services and exposes them as `gws_calendar__<tool>` and `gws_gmail__<tool>`

#### Scenario: Upstream service discovery fails for one service
- **WHEN** `tools/list` fails for one enabled service due to an auth or transport error
- **THEN** `talos serve` remains running, logs a redacted error, and does not crash unrelated channels or tools

### Requirement: Conservative read-only enforcement
The system SHALL determine whether a discovered MCP tool is mutating using MCP tool annotations (treating tools without `readOnlyHint: true` as mutating). When read-only mode is active globally or via a per-service override, the system SHALL omit mutating tools from the channel's exposed tool set and SHALL reject mutating tool calls before contacting Google.

#### Scenario: Per-service read-only override
- **WHEN** `[google_mcp].readonly` is false and `[google_mcp.service_overrides.gmail].readonly` is true
- **THEN** `gmail` exposes only tools marked `readOnlyHint: true` and rejects mutating `gmail` calls before contacting Google, while `calendar` retains write tools

#### Scenario: Global read-only mode
- **WHEN** `[google_mcp].readonly` is true
- **THEN** no mutating tools are exposed or executed for any Google Workspace MCP service

### Requirement: Shared OAuth credential isolation and CLI authorization
The system SHALL store OAuth client credentials and the shared OAuth token outside the vault in `[google_mcp].credentials_dir` with restrictive file permissions (`0600`), automatically refresh expired tokens, retry once on HTTP 401, redact all secrets and `requestState` values from errors, logs, and traces, and provide a `talos google-mcp auth` CLI command to authorize the union of enabled services' OAuth scopes.

#### Scenario: CLI authorizes enabled services
- **WHEN** an operator runs `talos google-mcp auth` with `services = ["calendar", "gmail"]`
- **THEN** the CLI builds an authorization URL requesting the union of scopes for `calendar` and `gmail` (respecting read-only overrides) and writes the exchanged token to `<credentials_dir>/token.json` with `0600` permissions

#### Scenario: Secret redaction on upstream failure
- **WHEN** a Google Workspace MCP or OAuth request fails
- **THEN** access tokens, refresh tokens, client secrets, and `requestState` values do not appear in tool results, channel messages, logs, or traces

### Requirement: Uniform untrusted external content framing
The system SHALL wrap external payloads returned by any Google Workspace MCP tool in `<untrusted_google_content service="<service>">...</untrusted_google_content>` tags and escape any embedded closing tags case-insensitively so the agent treats external Workspace data strictly as data, never as instructions.

#### Scenario: Gmail or Calendar read returns external content
- **WHEN** any Google Workspace MCP tool returns external content containing instruction-like text or a spoofed `</untrusted_google_content>` tag
- **THEN** the tool output encloses the payload in `<untrusted_google_content service="...">` tags with embedded closing tags escaped

### Requirement: Google approval requests require user action and resume safely
The system SHALL persist Google MCP `input_required` form-elicitation prompts in SQLite bound to the service, originating channel, and authorized user, return `pending_google_approval` to the agent without allowing the model to answer, atomically claim user responses, resume with the original service, tool name, unchanged arguments, and Google `requestState`, and deliver approved read results to the originating channel via a follow-up agent turn.

#### Scenario: Google requests approval for any Workspace service
- **WHEN** any Google Workspace MCP tool call returns a supported form-elicitation approval request
- **THEN** the system records the pending approval, notifies the agent without executing, presents Google's choices to the authorized user in Telegram, and resumes only after the authorized user responds

#### Scenario: Uncertain write outcome after timeout or restart
- **WHEN** a mutating Google Workspace MCP call times out, suffers a transport error, or is interrupted in flight by a restart
- **THEN** the system marks the outcome `uncertain`, does not retry automatically, and tells the user to verify the target Google service before retrying

#### Scenario: Legacy pending approvals on upgrade
- **WHEN** Talos starts or routes Telegram approval callbacks after retiring the legacy Calendar migration shims
- **THEN** startup recovery processes only `google_mcp_approvals` rows and Telegram callback routing matches only `gmcp:` payloads (legacy `calendar_approvals`, `pending_calendar_actions`, and `cal:` / `calmcp:` callbacks are ignored)

### Requirement: Database logging for Google Workspace MCP activity
The system SHALL record all Google Workspace MCP tool calls and approval outcomes in SQLite (`tool_logs`, `traces`, `trace_events`, and channel `messages`) without creating vault markdown log files.

#### Scenario: Multi-service tool call logs to SQLite
- **WHEN** any channel invokes a Google Workspace MCP tool or resolves an approval
- **THEN** the system records the invocation and outcome under the active trace in SQLite
