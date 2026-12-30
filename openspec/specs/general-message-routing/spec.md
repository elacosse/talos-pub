# general-message-routing Specification

## Purpose

Route regular messages sent to the Telegram General channel to the forum channel that produced the last assistant message, and deliver plain-text replies to that channel's topic.

## Requirements

### Requirement: Resolve last active forum channel from stored history
The system SHALL determine the routing target for the Telegram General channel from the most recent persisted `assistant` message whose channel is currently configured on the main Telegram bot.

#### Scenario: Last assistant message belongs to a configured forum channel
- **WHEN** the most recent persisted `assistant` message among main-bot channels belongs to channel `gtd`
- **THEN** `gtd` is selected as the routing target for the General channel, including after a service restart

#### Scenario: Dedicated-bot and removed channels are excluded
- **WHEN** the most recent persisted `assistant` message belongs to a removed channel or a channel configured with a dedicated bot token
- **THEN** the system skips that channel and selects the most recent persisted `assistant` message from a configured main-bot channel

#### Scenario: No eligible prior assistant message exists
- **WHEN** no configured main-bot channel has a persisted `assistant` message
- **THEN** no routing target is selected

### Requirement: Route General channel messages to the last active channel
The system SHALL route regular messages (text, voice, photo, and document) received in the Telegram General channel (`topic_id=None`, main bot) to the resolved last active channel when normal channel resolution does not match a single un-topicked channel.

#### Scenario: General message routes to last active channel
- **WHEN** an authorized user sends a regular message in the General channel and a last active main-bot channel exists
- **THEN** the system forwards the message into the target channel's configured `topic_id` (leaving the original in General) and dispatches the turn using that channel's instructions, permissions, history, and serialization lock

#### Scenario: Forward failure does not block routed turn
- **WHEN** forwarding a General message to the target channel's topic fails with a Telegram error
- **THEN** the system logs a warning and still dispatches the turn and sends the reply to that topic

#### Scenario: General message ignored when no target exists
- **WHEN** an authorized user sends a regular message in the General channel and no eligible last active channel exists
- **THEN** the system ignores the message silently without sending a reply

### Requirement: Deliver plain-text replies to the target channel topic
The system SHALL send the routed turn's plain-text reply chunks without a channel prefix to the target channel's configured Telegram topic (`ch.topic_id`).

#### Scenario: Target channel has a topic ID
- **WHEN** a General-routed turn produces reply chunks for a target channel with a configured `topic_id`
- **THEN** the system sends the plain-text reply chunks to that channel's `topic_id`

#### Scenario: Target channel has no topic ID
- **WHEN** a General-routed turn produces reply chunks for a target channel whose `topic_id` is `None`
- **THEN** the system sends the plain-text reply chunks to General (`message_thread_id=None`)

### Requirement: Preserve direct topics, dedicated bots, and commands
The system SHALL leave explicitly addressed topic messages, dedicated-bot messages, single-channel setups, and slash commands (`/id`, `/new`, `/dream`) unchanged.

#### Scenario: Direct specialist topic message
- **WHEN** an authorized user sends a message inside a specialist channel's Telegram topic
- **THEN** that channel handles the message and replies in that topic

#### Scenario: Slash command in General
- **WHEN** an authorized user sends `/new` or `/dream` in the General channel
- **THEN** the command is not routed to the last active channel
