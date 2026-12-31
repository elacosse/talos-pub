# Improvements Channel

The `improvements` channel is a dedicated Telegram feedback inbox that correlates user reports with recent cross-channel execution traces and messages, then writes self-contained Markdown handoff bundles into `Improvements/` in the vault for external coding agents (Claude Code, `agy`, or Codex).

## Access Boundary & Privacy

- **Channel-gated tools:** Only the `improvements` channel receives `list_recent_traces`, `get_trace_detail`, `get_channel_messages`, and `save_improvement_bundle`. Invocations from any other channel are rejected by `execute_tool`.
- **Vault containment:** Bundles are written through `VaultSandbox` to `Improvements/YYYY-MM-DD-<slug>.md` (with `-2`, `-3`, ... suffixes on same-day collisions). `Agents/Channels/` remains non-writable to prevent self-escalation.
- **Full access:** Trace payloads, messages, and bundle fields are available without redaction for all channels.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_recent_traces` | List recent traces across channels with optional `channel`, `status`, `since_hours`, and clamped `limit` (1–50, default 15). |
| `get_trace_detail` | Fetch a complete JSON timeline (`trace`, `events`, `model_calls`, `tool_logs`) for a single `trace_id`. |
| `get_channel_messages` | Read recent user/assistant messages for any channel (clamped `limit` 1–30, default 10). |
| `save_improvement_bundle` | Write a timestamped Markdown file under `Improvements/` with YAML frontmatter (`id`, `title`, `status: open`, `created_at`, `target_channel`, `trace_ids`) and embedded trace details. |

## Channel Setup

Create `Agents/Channels/improvements/channel.yaml` and `Agents/Channels/improvements/SYSTEM.md` in your vault:

```yaml
title: "Improvements"
topic_id: 99
max_tool_steps: 15

exclude_folders:
  - "Private"

skills: []
```

No database schema migrations are required beyond deploying the updated `talos` package.
