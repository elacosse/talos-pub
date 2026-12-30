# Talos Model Vault

This directory is a starter Obsidian vault configured for Talos.

## Quick Start

1. Copy this directory to your preferred location (or open it directly in Obsidian).
2. Run:

   ```bash
   uv run talos init --vault /absolute/path/to/your/vault
   ```

3. Set your Telegram IDs in `config/config.toml` and update `topic_id` (or `bot_token_env`) in each channel's `channel.yaml`.

## Layout

- `Agents/Channels/` — One folder per Telegram channel (`channel.yaml` + `SYSTEM.md`).
  - `general/` — General vault assistant and quick capture.
  - `tasks/` — Task capture and daily triage (`Tasks/Today.md`, `Tasks/Backlog.md`).
  - `papers/` — Paper summaries and reading notes (`Papers/`, `DataLake/Papers/`).
- `Agents/Skills/` — Reusable skill instructions (`<skill-name>/SKILL.md`) referenced by channels.
- `Agents/Memory/` — Long-term memory notes maintained by Talos when memory is enabled.
- `DataLake/imgs/` — Default directory for Telegram photo attachments.
- `DataLake/Papers/` — Default directory for downloaded or synced PDFs.
- `Granola/` — Default destination for synced Granola meeting notes.
- `Notes/` — General Markdown notes.
- `Papers/` — Paper review notes.
- `Tasks/` — Daily and backlog task lists.
