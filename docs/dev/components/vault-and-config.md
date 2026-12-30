# Vault & Configuration

## Overview

`src/talos/config.py` and `src/talos/vault.py` own two foundational concerns: (1) typed configuration loading from `config.toml`, channel `channel.yaml`/`SYSTEM.md` files, and skill `SKILL.md` directories, and (2) `VaultSandbox`, the security boundary mediating all agent file operations inside the Obsidian vault.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/config.py` | Config dataclasses, TOML/YAML loaders, channel discovery, path normalization, active-hours helper | `Config`, `StorageConfig`, `VaultConfig`, `AgentConfig`, `TranscriptionConfig`, `TelegramConfig`, `GranolaConfig`, `ZoteroConfig`, `LoggingConfig`, `GoogleMCPConfig` (imported from `google_mcp.registry`), `ChannelConfig`, `SkillSpec`, `DEFAULT_CONFIG_PATH`, `load_config`, `load_channels`, `normalize_rel_path`, `is_within_active_hours` |
| `src/talos/vault.py` | `VaultSandbox` file/search/web containment, skill loading, and frontmatter stamping | `VaultSandbox`, `stamp_updated_frontmatter`, `SYSTEM_HIDDEN_PREFIXES` |

## How It Works (Flow & Architecture)

1. **Global Config (`load_config`)**: Parses `config.toml` into `Config` and its section dataclasses (`StorageConfig`, `VaultConfig`, `AgentConfig`, `TranscriptionConfig`, `TelegramConfig`, `GranolaConfig`, `ZoteroConfig`, `LoggingConfig`, `GoogleMCPConfig`), validating timezone (`zoneinfo.ZoneInfo`), paths, and backend options.
2. **Channel & Skill Discovery (`load_channels`)**: Scans `<vault>/<channels_dir>/<channel>/` for `channel.yaml` and `SYSTEM.md` (creating `ChannelConfig` instances with merged defaults and per-channel overrides) and resolves each channel's listed `skills` from `<vault>/<skills_dir>/<skill>/SKILL.md` (`SkillSpec`).
3. **Vault Operations (`VaultSandbox`)**:
   - `resolve_path` normalizes vault-relative paths (`normalize_rel_path`), resolves symlinks, and rejects any path escaping `[vault].path`.
   - `_is_ignored` / `_is_file_allowed` enforces global `ignore_folders`, per-channel `exclude_folders`, and hides the memory directory (`Agents/Memory`) from generic vault tools.
   - Read/search methods: `list_files`, `build_file_tree`, `search_vault`, `read_file`.
   - Write methods: `write_file`, `edit_file`, `append_file`, `move_file` (automatically updating `updated` frontmatter via `stamp_updated_frontmatter` where applicable).
   - Web fetch: `fetch_url` provides bounded HTTP text fetching for agent turns.

## Configuration & Interfaces

- **Primary config file**: `config/config.toml` (template: [`config/config.example.toml`](../../../config/config.example.toml)).
- **Channel config**: `<vault>/Agents/Channels/<name>/channel.yaml` (template: [`config/channel.example.yaml`](../../../config/channel.example.yaml)) and `SYSTEM.md`.
- **Skill files**: `<vault>/Agents/Skills/<name>/SKILL.md`.
- **Vault directories** (configurable under `[vault]`):
  - `path` — Absolute path to the Obsidian vault root.
  - `channels_dir` — Default `"Agents/Channels"`.
  - `skills_dir` — Default `"Agents/Skills"`.
  - `attachments_dir` — Default `"DataLake/imgs"`.

## Invariants, Security & Gotchas

- **Path containment**: Every vault tool takes a vault-relative path; absolute paths, `..` traversal, and symlinks pointing outside `[vault].path` are rejected.
- **Self-escalation protection**: `VaultSandbox.operational_config` and `operational_prompt` block agent writes/edits/moves targeting channel configs (`channel.yaml`), channel prompts (`SYSTEM.md`), and skills (`SKILL.md`).
- **Memory isolation**: Generic vault tools cannot read or write the configured `Agents/Memory` directory; agents must use the scoped memory tools in `src/talos/memory/tools.py`.
- **Paper rating protection**: `_protect_paper_ratings` prevents agents from silently overwriting user-authored paper ratings in paper review notes.
- **Timezone scope**: Top-level `timezone` in `config.toml` governs Talos timestamps, heartbeats, health windows, and memory dreams without modifying host OS timezone settings.

## Testing & Related Docs

```bash
uv run pytest tests/test_talos.py tests/test_timezone.py \
  tests/test_operational_prompts.py tests/test_paper_ratings.py \
  tests/test_review_regressions.py --no-cov
```

- Related docs: [System Architecture](../architecture.md), [Project README Configuration Reference](../../../README.md#configuration-reference), [Memory & Dreaming](memory.md).
