# Agent Backends

## Overview

`src/talos/backends/` isolates all model-provider and subprocess-agent execution behind two backend implementations — `OpenAIBackend` and `PiBackend` — plus a shared per-turn Unix-socket MCP `ToolBroker` so external Pi agent processes call Talos's channel-scoped tools instead of accessing the vault directly.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/backends/openai.py` | Direct OpenAI Responses API tool loop | `OpenAIBackend`, `step_limit_message` |
| `src/talos/backends/pi.py` | Pi turn composition, channel/paper tool wiring, JSONL event parsing, result & trace handling | `PiBackend` |
| `src/talos/backends/pi_local.py` | Isolated local Pi subprocess launcher with temporary provider config & optional session persistence | `run_pi` |
| `src/talos/backends/mcp_broker.py` | Per-turn host-side Unix-socket tool broker dispatching MCP calls to `execute_tool` | `ToolBroker` |
| `src/talos/backends/mcp_bridge.py` | Stdio MCP bridge subprocess that forwards JSON-RPC requests to `ToolBroker` over a Unix socket | `exchange`, `handle`, `main` |

## How It Works (Flow & Architecture)

### Direct API Backend (`openai.py`)
`OpenAIBackend.run` runs the OpenAI Responses API tool loop (`_run_responses`). On each round up to `max_tool_steps`, it sends messages (including up to 4 verified recent JPEG photos), executes returned tool calls via `execute_tool`, logs model telemetry via `extract_openai_telemetry`, and stops with `step_limit_message` if the tool budget is exhausted.

### Subprocess Backend + Per-Turn MCP Tool Broker (`pi.py`, `mcp_broker.py`)

```mermaid
sequenceDiagram
    participant AR as AgentRunner
    participant BE as PiBackend
    participant BRK as ToolBroker (mcp_broker.py)<br/>Unix Socket
    participant SUB as pi subprocess
    participant BRG as mcp_bridge.py (stdio)
    participant EX as execute_tool()

    AR->>BE: run(channel, prompt, tools)
    BE->>BRK: start per-turn socket server
    BE->>SUB: spawn subprocess with MCP config pointing to mcp_bridge
    SUB->>BRG: MCP stdio JSON-RPC (tools/list, tools/call)
    BRG->>BRK: Unix socket request
    BRK->>EX: dispatch channel-scoped tool (enforcing call limits)
    EX-->>BRK: tool result
    BRK-->>BRG: response
    BRG-->>SUB: MCP stdio JSON-RPC response
    SUB-->>BE: final output + events
    BE->>BRK: stop & clean up socket
```

- **Pi (`pi.py` + `pi_local.py`)**: Writes a temporary per-turn provider configuration pointing Pi at `[agent].base_url` / `model` with channel-specific `pi_context_window`, `pi_max_output_tokens`, and `pi_timeout_seconds`. For every channel, Pi JSONL sessions are persisted for export/debugging when `logging.pi_session_dir` is set; otherwise Pi runs with `--no-session`. On paper turns, `PiBackend` attaches a `PaperSession` (`src/talos/papers/session.py`) providing `pdfvision` and bounded lookup budgets.

## Configuration & Interfaces

- **`config.toml` `[agent]`**:
  - `backend`: `"openai"` | `"pi"`
  - `model`, `base_url`, `reasoning`
- **`config.toml` `[logging]`**: `pi_session_dir`, `openai_store`.
- **`channel.yaml` overrides**: `agent_backend`, `agent_model`, `max_tool_steps`, `pi_context_window`, `pi_max_output_tokens`, `pi_timeout_seconds`.

## Invariants, Security & Gotchas

- **No direct vault credentials for subprocesses**: Pi receives Talos tools strictly over the ephemeral per-turn Unix-socket `ToolBroker`, which enforces channel permissions, tool budgets, and photo SHA-256 verification.
- **OS-level permissions**: Pi executes as the Talos service OS user and is not OS-sandboxed by Talos itself; review service-user permissions before enabling it.
- **Pi context vs. output budget**: `pi_max_output_tokens` must be strictly smaller than `pi_context_window` (and both must fit the inference server's `--max-model-len` / context window, e.g., `65536`).
- **Pi output encoding**: Pi subprocess output is captured as bytes. Invalid UTF-8 produces a failed trace with the raw stdout and stderr encoded in `pi_decode_error`; timeout bytes are preserved in `pi_timeout_output`.

## Testing & Related Docs

```bash
uv run pytest tests/test_responses_agent.py tests/test_pi_integration.py \
  tests/test_mcp_broker.py tests/test_channel_backend.py --no-cov
```

- Related docs: [Agent & Tools](agent-and-tools.md), [Quick Agent Execution Summary](../../agent-architecture.md).
