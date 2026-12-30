# Agent & Tools

## Overview

This component owns turn orchestration, prompt and runtime-context assembly, tool schema definitions, channel-scoped tool dispatch, verified photo access, and bounded subprocess execution. `AgentRunner` in `src/talos/agent.py` is the single entry point for both interactive Telegram turns and scheduled heartbeats, delegating model execution to one of the backends in `src/talos/backends/`.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/agent.py` | Turn/heartbeat orchestration, channel override resolution, prompt/context assembly, backend dispatch | `AgentRunner`, `build_system_prompt`, `build_runtime_context` |
| `src/talos/tool_schemas.py` | Shared OpenAI-format tool definitions and translation to MCP tool schemas | `mcp_tools`, tool schema lists (vault, history, web, Zotero, papers, health, improvements) |
| `src/talos/tool_executor.py` | Channel-scoped tool execution, availability/permission enforcement and logging | `execute_tool` |
| `src/talos/photo_tools.py` | Shared photo validation, prompt annotation, `view_photo` schema, and verified photo reads for the Pi tool broker | `prepare_broker_photos`, `VIEW_PHOTO_TOOL`, `PHOTO_UNAVAILABLE_ERROR`, `view_photo` |
| `src/talos/bounded_process.py` | Subprocess runner enforcing maximum stdout size and wall-clock deadline | `run_bounded` |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    CALLER["service.py / cli.py"] --> AR["AgentRunner.run_turn / run_heartbeat"]
    AR --> TRACE["trace_scope<br/>(tracing.py)"]
    AR --> PROMPT["build_system_prompt<br/>+ build_runtime_context"]
    PROMPT --> MEM["memory/prompt.py"]
    PROMPT --> HLTH["health/overview.py<br/>(health channel only)"]
    AR --> PAP["papers/pipeline.py<br/>(paper channels)"]
    AR --> BE{"Selected Backend"}
    BE -->|"openai"| OAI["OpenAIBackend"]
    BE -->|"pi"| PI["PiBackend"]
    OAI --> EXEC["execute_tool"]
    PI --> EXEC
    EXEC --> STORE["ConversationStore.log_tool_call"]
```

1. **Channel Override Resolution**: `AgentRunner._for_channel` merges global `[agent]` settings with per-channel `channel.yaml` overrides (`agent_backend`, `agent_model`, `max_tool_steps`, Pi limits, `paper_analysis_*`, etc.).
2. **System Prompt & Runtime Context**:
   - `build_system_prompt` combines the channel's `SYSTEM.md`, enabled `SKILL.md` files, and tool usage rules.
   - `build_runtime_context` appends current local date/time (using configured `timezone`), Global and Channel Markdown memory sections (from `memory/prompt.py`), and — for the health channel only — a bounded read-only `health_overview` snapshot.
3. **Active Tool Set (`_channel_active_tools`)**:
   - **Always available (vault/history/web)**: `list_files`, `search_vault`, `search_history`, `read_file`, `write_file`, `edit_file`, `append_file`, `move_file`, `fetch_url`.
   - **Zotero/Papers channels** (`zotero_group_id` set): `find_zotero_pdf`, `download_paper_pdf`, `zotero_search`, `zotero_add_paper`, `zotero_save_note`.
   - **Health channel**: `health_overview`.
   - **Improvements channel**: `list_recent_traces`, `get_trace_detail`, `get_channel_messages`, `save_improvement_bundle`.
   - **Memory subsystem** (when `memory.toml` live tools are enabled): scoped memory read/write tools from `src/talos/memory/tools.py`.
   - **Google Workspace MCP** (when `[google_mcp].enabled = true` and channel `google_mcp` lists enabled services): dynamic `gws_<service>__*` tools from `src/talos/google_mcp/tools.py`.
4. **Execution & Logging**: `execute_tool` validates that the requested tool is enabled for the channel, invokes the underlying handler (`VaultSandbox`, `ConversationStore`, `memory`, `papers`, `health`, `improvements`, `google_mcp`), and records the call without channel-specific redaction or payload truncation in `tool_logs`.
5. **Re-exports**: Existing imports of `ConversationStore` and `execute_tool` from `talos.agent` remain supported for compatibility.

## Configuration & Interfaces

- **`config.toml`**: `[agent]` (`backend`, `model`, `base_url`, `reasoning`), `[logging]` (`trace_retention_days`, `openai_store`), `[google_mcp]` (`enabled`, `services`, `readonly`).
- **`channel.yaml`**: `agent_backend`, `agent_model`, `max_tool_steps` (range `1–100`; default `40` with Zotero, `8` otherwise), `skills`, `zotero_group_id`, `exclude_folders`.
- **MCP translation**: `tool_schemas.mcp_tools` converts the OpenAI tool schema list into MCP tool definitions consumed by `src/talos/backends/mcp_broker.py`.

## Invariants, Security & Gotchas

- **Defense-in-depth tool gating**: Even if a model or external CLI agent guesses a restricted tool name (e.g., `health_overview` or `save_improvement_bundle` from another channel), `execute_tool` rejects it.
- **Photo verification**: `view_photo` in `photo_tools.py` re-checks that the requested attachment belongs to the current channel/context, exists on disk, and still matches its recorded SHA-256 digest before returning image data.
- **Bounded subprocesses**: `run_bounded` terminates child processes that exceed wall-clock deadlines or stdout limits instead of hanging or buffering unbounded output in memory.
- **Trace pruning**: `AgentRunner._maybe_prune_traces` periodically prunes expired traces and Pi session files according to `logging.trace_retention_days`.
- **Shared logging**: Health and other channels use the same trace, tool, and model logging behavior.

## Testing & Related Docs

```bash
uv run pytest tests/test_step_limits.py tests/test_system_prompt_integrity.py \
  tests/test_history_limit.py tests/test_bounded_process.py \
  tests/test_channel_backend.py tests/test_operational_prompts.py --no-cov
```

- Related docs: [Agent Backends](backends.md), [Vault & Configuration](vault-and-config.md), [Quick Agent Execution Summary](../../agent-architecture.md).
