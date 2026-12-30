# execution-recovery Specification

## Purpose

Make interrupted agent work and failed background responses visible for safe review.

## Requirements

### Requirement: Interrupted work exposes review evidence
The system SHALL report a timeout with bounded, redacted evidence of completed and unresolved tool calls, without asserting that unresolved actions failed.

#### Scenario: Timeout after a write
- **WHEN** an agent times out after a file edit completes
- **THEN** the result identifies the completed edit for review and warns that other actions may have completed
- **AND** the system does not automatically repeat the edit

### Requirement: Bound diagnostic evidence for agent turns
The system SHALL bound trace detail returned to the improvements agent and identify omitted material, while retaining full traces for authorized inspection.

#### Scenario: Large trace is inspected
- **WHEN** a trace exceeds the diagnostic response budget
- **THEN** the agent receives a bounded summary with an omission notice and a reference to the full trace

### Requirement: Identify timeout contributors
The system SHALL retain bounded diagnostic counts for output truncation, tool activity, and elapsed time when a Pi turn times out.

#### Scenario: Timeout with truncated output
- **WHEN** a Pi turn times out after model output reaches its limit
- **THEN** its trace distinguishes output truncation from the timeout without reporting an unverified root cause

### Requirement: Suppressed heartbeat failures are visible
The system SHALL record suppressed malformed or failed heartbeats as non-success outcomes without exposing sensitive content. Heartbeat parsing SHALL support `[SILENT]` on the final non-empty line and a line-leading `[CHECK-IN]` marker so non-thinking models can separate reasoning from user-facing check-ins. Only the delivered check-in text SHALL be saved to conversation history.

#### Scenario: Failed heartbeat is suppressed
- **WHEN** a heartbeat reply contains a Pi tool-failure prefix or is otherwise withheld
- **THEN** its trace records a failure category without raw health content

#### Scenario: Silent heartbeat completes
- **WHEN** the backend returns only `[SILENT]` or reasoning followed by `[SILENT]` as the sole final non-empty line (without malformed system or tool markers)
- **THEN** the heartbeat completes without sending a message or recording an error

#### Scenario: Delimited check-in strips leading reasoning
- **WHEN** a heartbeat reply includes reasoning followed by a line starting with `[CHECK-IN]` and a non-empty user message (without `[SILENT]` in that message or malformed markers)
- **THEN** Talos delivers only the text after `[CHECK-IN]` and saves only that text to conversation history

#### Scenario: Silence marker has extra text
- **WHEN** a heartbeat reply contains `[SILENT]` when `[SILENT]` is not the sole final non-empty line, an empty `[CHECK-IN]` body, `[SILENT]` inside a `[CHECK-IN]` body, a mid-line `[CHECK-IN]` without a valid line-leading marker, or malformed markers (`</think>`, `[SYSTEM`, `[tool calls:]`)
- **THEN** Talos withholds the whole response and records a malformed heartbeat

### Requirement: Report a rejected Zotero note save accurately
When a Pi paper turn reaches its tool step limit before the requested Zotero note save can run, Talos SHALL report the rejection from the tool result.

#### Scenario: Vault edit succeeds and Zotero save is rejected
- **WHEN** a vault edit succeeds and the broker rejects the requested Zotero save at the step limit
- **THEN** the reply reports that the requested Zotero save did not run
- **AND** the reply omits generated claims of a successful sync

### Requirement: Treat read_file not-found as a non-fatal lookup miss
When `read_file` targets a permitted path that does not exist, the tool SHALL return a file-not-found message without flagging a tool failure. Permission errors, path escapes, and other tool failures SHALL continue to fail and trigger the Pi tool-failure warning.

#### Scenario: Benign read_file miss before normal reply
- **WHEN** a Pi turn calls `read_file` on a missing permitted path and finishes with a normal reply
- **THEN** the tool returns a file-not-found message with `is_error = false`
- **AND** Talos records `completed` and delivers the reply without a tool-failure warning

#### Scenario: Real tool failure still warns and marks error
- **WHEN** a Pi turn fails with a permission error, `edit_file` mismatch, or step-limit rejection
- **THEN** Talos records `error` and prepends the tool-failure warning
