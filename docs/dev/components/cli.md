# CLI

## Overview

`src/talos/cli.py` defines the `talos` Typer CLI (exposed via `talos = "talos:cli"` in `pyproject.toml`), providing initialization, service startup, status inspection, channel/skill scaffolding, Granola/Memory operations, and trace inspection/pruning.

## Module & File Map

| File | Responsibility | Key Symbols / Commands |
| --- | --- | --- |
| `src/talos/cli.py` | Main Typer CLI and command groups (`channel`, `skill`, `granola`, `traces`, `memory`, `google-mcp`) | `app`, `init_cmd`, `serve_cmd`, `status_cmd`, `channel_add`, `channel_list`, `skill_add`, `granola_folders`, `granola_sync`, `granola_retry_conflict`, `traces_list`, `traces_show`, `traces_prune`, `memory_status`, `memory_dream`, `google_mcp_auth` |

## How It Works (Flow & Architecture)

1. **Environment Loading**: On CLI startup, `cli.py` loads `.env` via `python-dotenv` without overriding environment variables already present in the shell/process environment.
2. **Command Groups**:
   - **Core lifecycle**:
     - `talos init --vault <path>` — Creates `config/config.toml` (only if missing; never overwrites existing config) and scaffolds channel/skill directories in the vault.
     - `talos serve` — Boots the asyncio runtime in `src/talos/service.py` (Telegram bots, Granola/Zotero pollers, heartbeats, memory dreaming loop) with graceful `SIGINT`/`SIGTERM` shutdown.
     - `talos status` — Reports integration poll status and unresolved Granola conflicts via `src/talos/poll_status.py`.
   - **Vault scaffolding**:
     - `talos channel add <name>` / `talos channel list` — Creates or lists `<vault>/Agents/Channels/<name>/channel.yaml` and `SYSTEM.md`.
     - `talos skill add <name>` — Creates `<vault>/Agents/Skills/<name>/SKILL.md`.
   - **Granola**:
     - `talos granola folders`, `talos granola sync`, `talos granola retry-conflict`.
   - **Traces**:
     - `talos traces list`, `talos traces show <trace_id>`, `talos traces prune` — Queries or prunes execution traces in SQLite.
   - **Memory**:
     - `talos memory status`, `talos memory dream` — Inspects memory dreaming cursor/hash state or triggers an on-demand channel/global dream pass.
   - **Google Workspace MCP**:
     - `talos google-mcp auth` — Runs the interactive OAuth consent flow for configured `[google_mcp].services` and writes `token.json`.

## Configuration & Interfaces

- **Global option**: Most commands accept `--config <path>` (default `config/config.toml` in the current working directory).
- **Entry point**: `uv run talos ...` (defined in `pyproject.toml` under `[project.scripts]`).
- **Environment**: Reads `.env` from the working directory; shell-provided env vars take precedence.

## Invariants, Security & Gotchas

- **Non-destructive `init`**: `talos init` will not overwrite an existing `config/config.toml`; verify `[vault].path` manually if re-running in an existing checkout.
- **Overwriting `channel add`**: Re-running `talos channel add <existing>` overwrites that channel's `channel.yaml`, so edit `channel.yaml` directly after initial creation.
- **Working-directory sensitivity**: Relative `config.toml`, `.env`, and `[storage].db_path` paths resolve relative to the current working directory — always set a stable working directory or pass `--config` in systemd/Docker deployments.

## Testing & Related Docs

```bash
uv run pytest tests/test_talos.py tests/test_poll_status.py \
  tests/test_tracing.py tests/test_memory_service.py --no-cov
```

- Related docs: [Project README](../../../README.md), [Service & Integrations](service-and-integrations.md), [Storage & Tracing](storage-and-tracing.md).
