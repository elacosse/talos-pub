# Agent execution architecture

`AgentRunner` in `src/talos/agent.py` is the entry point for channel turns and heartbeats. It resolves channel overrides, records conversation messages and delegates execution to a backend. Existing imports of `ConversationStore` and `execute_tool` from `talos.agent` remain available.

The execution components are:

- `src/talos/conversation_store.py`: SQLite conversation history, attachments, tool logs and integration state.
- `src/talos/tool_schemas.py`: channel tool definitions and translation to MCP definitions.
- `src/talos/tool_executor.py`: channel tool execution, availability checks and logging.
- `src/talos/photo_tools.py`: verified photo access for the Pi tool broker.
- `src/talos/backends/openai.py`: OpenAI Responses API execution.
- `src/talos/backends/pi.py`: Pi turn preparation and result handling; `src/talos/backends/pi_local.py` owns the isolated Pi process and temporary provider configuration.
- `src/talos/backends/mcp_broker.py` and `src/talos/backends/mcp_bridge.py`: the per-turn tool broker and MCP bridge used by Pi.

Tool access remains scoped to the channel and its configured step limit. A photo is checked again when a backend requests it; a changed or unavailable attachment is not exposed. Pi can inspect a permitted PDF page through the pdfvision broker; responses report page coverage and remain provisional because page delivery does not verify model interpretation.

When adding a backend, keep process-specific configuration and response handling in that backend. Reuse the channel tool executor and broker rather than granting the process direct vault access. Preserve the tests for channel overrides, tool limits, attachments, errors and heartbeats.

For deeper developer documentation, see [System Architecture](dev/architecture.md), [Agent & Tools](dev/components/agent-and-tools.md), and [Agent Backends](dev/components/backends.md).
