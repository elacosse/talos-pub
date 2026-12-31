# channel-context-window Specification

## Purpose

Allows each channel to configure how many prior conversation messages from the current epoch are injected into agent prompts, enforced consistently across all agent backends while preserving complete persisted chat history for search and future long-term memory features.

## Requirements

### Requirement: Per-channel history limit configuration
The system SHALL support an optional `history_messages` integer setting in each channel's `channel.yaml` configuration file, defaulting to `20` when omitted, and accepting integer values from `0` through `200` inclusive.

#### Scenario: Default when omitted
- **WHEN** a channel's `channel.yaml` does not specify `history_messages`
- **THEN** the channel loads with a history limit of `20` messages

#### Scenario: Valid configured boundary values
- **WHEN** a channel's `channel.yaml` sets `history_messages` to `0`, `1`, `20`, or `200`
- **THEN** the channel loads with that exact integer history limit

#### Scenario: Invalid configured values are rejected
- **WHEN** a channel's `channel.yaml` sets `history_messages` to a negative integer, an integer greater than `200`, a boolean, a string, a floating-point number, or `null`
- **THEN** channel loading fails with a validation error referencing `history_messages`

### Requirement: Consistent prompt history window across backends
The system SHALL include at most the channel's configured `history_messages` most recent prior messages from the current channel epoch in every agent turn prompt and heartbeat prompt, regardless of which agent backend (`openai` or `pi`) executes the request.

#### Scenario: Backend honors values above 10 without hidden truncation
- **WHEN** a channel has 15 prior messages in the current epoch and `history_messages` is set to `12`
- **THEN** the agent prompt receives all 12 most recent prior messages on `openai` and `pi` backends

#### Scenario: Backend honors smaller custom limits
- **WHEN** a channel has 15 prior messages in the current epoch and `history_messages` is set to `4`
- **THEN** the agent prompt receives only the 4 most recent prior messages in chronological order

#### Scenario: Zero history window omits prior chat messages
- **WHEN** a channel has prior messages in the current epoch and `history_messages` is set to `0`
- **THEN** no prior chat messages are included in the turn prompt, and the current user message (including any attached photos) is still processed normally

#### Scenario: Heartbeat prompts honor channel history limit
- **WHEN** a heartbeat runs for a channel with a configured `history_messages` value (including `0` or a custom positive integer)
- **THEN** the heartbeat prompt receives at most that many recent messages from the current epoch

### Requirement: Full transcript persistence is unaffected by prompt history limit
The system SHALL continue persisting all user messages, assistant replies, and attachments to the conversation store and full-text search index regardless of the channel's `history_messages` setting.

#### Scenario: Messages remain stored and searchable when history_messages is zero
- **WHEN** a channel has `history_messages` set to `0` and completes a user turn
- **THEN** both the user message and assistant reply are stored in the conversation database and remain discoverable via history search
