# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Vault file operations, SSRF-safe `fetch_url`, and automatic YAML `updated:` frontmatter stamping.
- SQLite `FTS5` conversation store (`talos.agent`) with `/new` epoch session resets, cross-session `search_history`, tool execution audit logs, and swappable `OpenAI` and CLI (`pi`, `goose`, `openclaw`, `hermes`) agent runners.
- FastAPI Granola webhook receiver and Telegram router (`talos.service`) with `Standard Webhooks` HMAC-SHA256 signature verification, event deduplication with retry-safe rollback on failure, collapsed transcript callout rendering (`> [!abstract]-`), 1.0s message debouncing, and pluggable voice transcription (`openai` and `faster-whisper`).
- Typer CLI (`talos.cli`) providing `talos init`, `talos serve`, `talos channel add/list`, `talos skill add`, and `talos granola folders/webhook-create`.

### Changed
- Run AGY locally with its normal account and a Talos MCP bridge; photo and paper workflows remain available, and PDF verification is advisory.

### Removed
- Docker AGY, projected workspaces, OS sandbox wrappers, and global and per-channel folder restrictions. Existing Docker and exclusion configurations require migration; see the README.
