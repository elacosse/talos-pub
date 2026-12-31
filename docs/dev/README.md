# Talos Developer Documentation

Welcome to the developer documentation for **Talos** — a multi-channel personal agent service connecting Telegram conversations, an Obsidian vault, local SQLite storage, and optional integrations (Granola, Zotero/papers, Apple Health, and modular Markdown memory).

This `docs/dev/` directory explains **how the system is implemented** so engineers and coding agents can orient quickly, locate the right module, understand invariants, and run targeted tests.

## Start Here

- **[System Architecture & Implementation Overview](architecture.md)** — End-to-end architecture diagram, Telegram turn lifecycle, background schedulers, persistence layout, and security/trust boundaries.
- **[Quick Agent Execution Summary](../agent-architecture.md)** — Short overview of `AgentRunner`, backends, and tool brokering.
- **[Repository Engineering & Guardrails](../../AGENTS.md)** — `make check` workflow, coverage requirements (100% branch coverage), and anti-slop conventions.
- **[Development Setup](../../development.md)** — `uv` setup, `Makefile` targets, pre-commit hooks, and IDE tooling.

## Component Developer Guides

Every module in `src/talos/`, `src/talos_observability/`, and `ios/` belongs to one of the 13 component guides below. Each guide follows the same 6-section layout: *Overview, Module & File Map, How It Works, Configuration & Interfaces, Invariants/Security/Gotchas, Testing & Related Docs*.

### Core Runtime

| Component | Source Paths | What It Covers |
| --- | --- | --- |
| [Service & Integrations](components/service-and-integrations.md) | `src/talos/service.py`, `src/talos/granola.py`, `src/talos/poll_status.py` | Telegram bots/routing, voice transcription, photo/PDF intake, Granola/Zotero polling, heartbeats, memory dreaming loop, Google MCP approval callbacks |
| [Agent & Tools](components/agent-and-tools.md) | `src/talos/agent.py`, `tool_schemas.py`, `tool_executor.py`, `photo_tools.py`, `bounded_process.py` | `AgentRunner`, system prompt & runtime context assembly, tool schema registry & MCP export, channel-scoped dispatch, step limits, verified photo access |
| [Agent Backends](components/backends.md) | `src/talos/backends/` | OpenAI Responses API, OpenAI-compatible Chat Completions, Pi isolated runtime, per-turn Unix-socket `ToolBroker` & Pi extension, PDF image batching |
| [Vault & Configuration](components/vault-and-config.md) | `src/talos/config.py`, `src/talos/vault.py` | `config.toml` dataclasses, timezone resolution, channel YAML & `SYSTEM.md` loading, skill discovery, `VaultSandbox` path containment & write protection |
| [Storage & Tracing](components/storage-and-tracing.md) | `src/talos/conversation_store.py`, `src/talos/tracing.py` | SQLite schema, `/new` context windows, attachments, tool logs, integration state, `trace_scope` correlation, complete event storage, retention |

### Feature Subsystems

| Component | Source Paths | What It Covers |
| --- | --- | --- |
| [Google Workspace MCP](components/google-mcp.md) | `src/talos/google_mcp/` | Host-side Google Workspace MCP JSON-RPC/SSE client, OAuth token store, dynamic `gws_<service>__*` tools, SQLite approval store, Telegram inline-button approvals |
| [Memory & Dreaming](components/memory.md) | `src/talos/memory/` | `memory.toml` config, locked Markdown store with SHA-256 conflict detection, runtime prompt injection, live memory tools, offline Channel & Global Dreaming |
| [Papers & Zotero](components/papers.md) | `src/talos/papers/` | Python-owned paper intake/acquisition/publication pipeline, SSRF-safe PDF downloads, Poppler text extraction, Responses & Pi `pdfvision` inspection, Zotero sync |
| [Apple Health & Dashboard](components/health.md) | `src/talos/health/` | Atomic HealthKit batch importer, read-only `health_overview` snapshot, loopback ingestion receiver, private Tailscale-fronted dashboard |
| [Observability Dashboard](components/observability.md) | `src/talos_observability/` | Standalone, read-only, channel-agnostic developer web UI & JSON API for error triage, trace waterfalls, friction/feature insights, and memory monitoring |
| [Improvements Channel](components/improvements.md) | `src/talos/improvements.py` | Channel-gated cross-channel trace/message inspection, unredacted access across channels, Markdown handoff bundle writer under `Improvements/` |

### Tooling & iOS

| Component | Source Paths | What It Covers |
| --- | --- | --- |
| [CLI](components/cli.md) | `src/talos/cli.py` | Typer CLI commands (`init`, `serve`, `status`, `channel`, `skill`, `granola`, `traces`, `memory`, `google-mcp`) and `.env` loading |
| [iOS HealthKit App](components/ios-app.md) | `ios/TalosHealth/`, `ios/Tests/` | Swift HealthKit exporter, JSON v1 batch format & sizing, export journal, direct outbox/transport vs. Obsidian Sync folder delivery, `ios/test.sh` |

## Operational & Feature Guides

User-facing setup, rollout, and domain behavior docs live outside `docs/dev/` and are cross-linked from the component docs above:

- [Project README & Configuration Reference](../../README.md)
- [Model Evaluations & TOML Suite](../evaluations.md) & [Eval Quickstart](../../evals/README.md)
- [Health Context for the Agent](../health-context.md)
- [Health Dashboard Calculations & Private Access](../health-dashboard.md)
- [Improvements Channel Setup](../improvements-channel.md)
- [Paper PDF Workflow](../paper-pdf-workflow.md)
- [Model Vault Template](../../model-vault/README.md)
- [iPhone App Setup & Batch Contract](../../ios/README.md)
- [Installation](../../installation.md) & [Publishing](../../publishing.md)
