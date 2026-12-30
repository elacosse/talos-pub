# gtd-google-calendar Specification

## Purpose

Provides brokered Google Calendar read, create, update, delete, and RSVP capabilities for opt-in channels (`gtd`) while preserving Talos's sandbox boundary, enforcing Google Workspace MCP service controls, framing untrusted invite content, and logging all activity to SQLite like other channels.

## Requirements

### Requirement: Dedicated calendar channel skill and prompt guidance
The system SHALL provide a dedicated `google-calendar` channel skill document and `gtd` prompt rule instructing the agent on using discovered `gws_calendar__*` tools, using the channel runtime timezone for RFC3339 datetimes, plain-text Telegram event formatting, `<untrusted_google_content>` handling, and how to respond when Google requests approval.

#### Scenario: Staged mutation response in channel
- **WHEN** a `gws_calendar__*` tool reports pending Google approval during a `gtd` turn
- **THEN** the channel skill instructs the agent not to retry the call or claim completion, and instead to inform the user to respond to the Google approval prompt

### Requirement: Calendar events are created individually
The system SHALL expose individual event creation and SHALL NOT expose a batch event creation tool.

#### Scenario: User requests multiple events
- **WHEN** a user asks to create several events
- **THEN** the agent uses individual event creation calls and reports the outcome of each call
