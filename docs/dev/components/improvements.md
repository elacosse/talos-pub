# Improvements Channel

## Overview

`src/talos/improvements.py` backs the dedicated `improvements` Telegram channel — a feedback inbox where the user reports bugs or desired tweaks, the agent correlates those reports against recent cross-channel execution traces and conversation messages, and saves self-contained Markdown handoff bundles under `Improvements/` in the vault for external coding agents.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/improvements.py` | Cross-channel trace listing/detail queries, channel message lookup, and Markdown handoff bundle writer | `list_recent_traces`, `get_trace_detail`, `get_channel_messages`, `save_improvement_bundle` |

## How It Works (Flow & Architecture)

1. The user describes an issue or improvement idea in the `improvements` Telegram topic/bot.
2. The agent inspects recent activity using three read-only diagnostic tools:
   - `list_recent_traces` — Lists recent traces across channels (filterable by `channel`, `status`, `since_hours`; `limit` clamped to `1–50`, default `15`).
   - `get_trace_detail` — Returns a complete JSON timeline (`trace`, `events`, `model_calls`, `tool_logs`) for a given `trace_id`.
   - `get_channel_messages` — Fetches recent user/assistant messages for any channel (`limit` clamped to `1–30`, default `10`).
3. Once root context is gathered, the agent calls `save_improvement_bundle`, which writes `Improvements/YYYY-MM-DD-<slug>.md` (appending `-2`, `-3`, ... on same-day slug collisions) via `VaultSandbox` with YAML frontmatter (`id`, `title`, `status: open`, `created_at`, `target_channel`, `trace_ids`) and embedded trace details.

## Configuration & Interfaces

- **Channel setup**: Configured via `<vault>/Agents/Channels/improvements/channel.yaml` and `SYSTEM.md` (see [Improvements Channel Setup](../../improvements-channel.md)).
- **Tool schemas**: Registered in `src/talos/tool_schemas.py` and dispatched exclusively for the `improvements` channel in `src/talos/tool_executor.py`.

## Invariants, Security & Gotchas

- **Strict channel gating**: Only the `improvements` channel receives these four tools; `execute_tool` rejects invocations from any other channel.
- **Unredacted inspection**: All channels, including Health, use the same message and trace access. Returned data and saved bundles can contain health details, credentials, and media payloads.
- **Vault containment**: Bundles are written exclusively through `VaultSandbox` under `Improvements/`; `Agents/Channels/` remains non-writable to prevent self-escalation.

## Testing & Related Docs

```bash
uv run pytest tests/test_improvements.py --no-cov
```

- Related docs: [Improvements Channel Setup](../../improvements-channel.md), [Storage & Tracing](storage-and-tracing.md), [Agent & Tools](agent-and-tools.md).
