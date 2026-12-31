# telegram-action-confirmation Specification

## Purpose

Provides an out-of-band Telegram inline keyboard (`[Confirm]` / `[Cancel]`) confirmation workflow backed by persistent pending-action records so high-risk calendar mutations cannot be executed by the LLM without an explicit human tap from the authorized Telegram user, while preserving full observability tracing and conversation history continuity.

## Requirements

### Requirement: Google approval is controlled by the authorized user
The system SHALL present Google Workspace MCP approval requests for any enabled service to the authorized Telegram user. The model SHALL NOT answer those requests. Talos SHALL NOT apply a separate confirmation policy on top of Google approvals.

#### Scenario: Google requests approval
- **WHEN** Google requests approval for any Google Workspace MCP operation
- **THEN** the authorized user can respond through Telegram and the model cannot approve the request

#### Scenario: Google does not request approval
- **WHEN** Google permits a Google Workspace MCP operation without approval
- **THEN** Talos adds no separate confirmation prompt

### Requirement: Google approval outcomes remain observable
The system SHALL record Google Workspace MCP approval and operation outcomes in traces and channel history (including the service name and origin trace link). The system SHALL report uncertain outcomes without claiming success.

#### Scenario: Google approval completes
- **WHEN** the user accepts or declines a Google Workspace MCP approval request
- **THEN** the system records the decision, service, and resulting operation outcome without exposing secrets
