# structured-logging Specification

## Purpose

Provides structured JSON stderr logging across the Talos service with UTC timestamps, configurable verbosity, third-party noise suppression, and automatic `trace_id` correlation from active execution traces.

## Requirements

### Requirement: Structured JSON service logging with trace correlation
The Talos service SHALL configure structured JSON logging to stderr at startup so every emitted log line contains an ISO-8601 UTC `timestamp`, `level`, `logger`, and `message`, and SHALL include the active `trace_id` whenever a trace scope is active.

#### Scenario: Log emitted inside an active trace scope
- **WHEN** any Talos module logs a record while an agent turn, heartbeat, or memory dream trace scope is active
- **THEN** the emitted JSON line on stderr includes `timestamp`, `level`, `logger`, `message`, and the active `trace_id`

#### Scenario: Log emitted outside a trace scope
- **WHEN** a lifecycle, poller, or startup event logs outside any active trace scope
- **THEN** the emitted JSON line on stderr includes `timestamp`, `level`, `logger`, and `message` with `trace_id` omitted or null

#### Scenario: Exception stack trace is structured
- **WHEN** a logger records an exception (`exc_info=True` or `logger.exception`)
- **THEN** the emitted JSON object includes the formatted exception traceback in an `exception` field without breaking single-line JSON formatting

### Requirement: Configurable log level and third-party noise suppression
The Talos service SHALL default to `INFO` verbosity, respect `TALOS_LOG_LEVEL` when set to a valid Python logging level, and suppress noisy third-party transport loggers (`httpx`, `httpcore`, `telegram`, `telegram.ext`) below `WARNING` unless explicitly overridden.

#### Scenario: Default service startup emits INFO lifecycle logs
- **WHEN** the Talos service starts without `TALOS_LOG_LEVEL` set
- **THEN** Talos `INFO` logs (such as startup, poller completions, and dream outcomes) appear on stderr while routine `httpx` and `telegram` polling `INFO` chatter is suppressed

#### Scenario: Invalid TALOS_LOG_LEVEL fails safely or falls back clearly
- **WHEN** `TALOS_LOG_LEVEL` is set to an unrecognized level name
- **THEN** startup falls back to `INFO` and logs a `WARNING` naming the invalid value
