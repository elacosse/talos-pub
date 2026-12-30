# Google Workspace MCP Integration

Talos connects to Google Workspace MCP servers (`https://<service>mcp.googleapis.com/mcp/v1`) through a single host-side JSON-RPC 2.0 broker (`src/talos/google_mcp/`):
- `auth.py`: `GoogleOAuthTokenStore`, `GoogleMCPError`, and `scrub_secrets`.
- `client.py`: `GoogleMCPClient` JSON-RPC/SSE transport and approval prompt parsing.
- `store.py`: `GoogleMCPApprovalStore` SQLite persistence (`google_mcp_approvals`).
- `registry.py`, `tools.py`, `telegram.py`: service registry, dynamic tool builder/executor, and Telegram inline-button approval controller.

## Supported Services

| Service | Default Endpoint | Read-Write Scope | Read-Only Scope |
| --- | --- | --- | --- |
| `calendar` | `https://calendarmcp.googleapis.com/mcp/v1` | `calendar` | `calendar.readonly` |
| `gmail` | `https://gmailmcp.googleapis.com/mcp/v1` | `gmail.modify` | `gmail.readonly` |
| `drive` | `https://drivemcp.googleapis.com/mcp/v1` | `drive` | `drive.readonly` |
| `docs` | `https://docsmcp.googleapis.com/mcp/v1` | `documents` | `documents.readonly` |
| `sheets` | `https://sheetsmcp.googleapis.com/mcp/v1` | `spreadsheets` | `spreadsheets.readonly` |
| `slides` | `https://slidesmcp.googleapis.com/mcp/v1` | `presentations` | `presentations.readonly` |
| `tasks` | `https://tasksmcp.googleapis.com/mcp/v1` | `tasks` | `tasks.readonly` |
| `chat` | `https://chatmcp.googleapis.com/mcp/v1` | `chat.messages` | `chat.messages.readonly` |
| `workspace` | `https://workspacemcp.googleapis.com/mcp/v1` | `drive.readonly` | `drive.readonly` |

## Configuration

### 1. Global config (`config.toml`)

```toml
[google_mcp]
enabled = true
credentials_dir = "/data/google-workspace-mcp"
services = ["calendar", "gmail"]
readonly = false
approval_ttl_minutes = 15
timeout_seconds = 30

# Optional per-service overrides
[google_mcp.service_overrides.gmail]
readonly = true
```

### 2. Channel opt-in (`channel.yaml`)

Any channel can opt into a subset of globally enabled services:

```yaml
title: GTD
google_mcp:
  - calendar
  - tasks
```

A channel receives tools only for the intersection of `[google_mcp].services` and its own `google_mcp` list. Discovered tools are exposed as `gws_<service>__<mcp_tool>`.

## OAuth Setup

1. Place your Google Desktop OAuth `client_secret.json` in `[google_mcp].credentials_dir` (outside the Obsidian vault, `chmod 600`).
2. Run:

```bash
uv run talos google-mcp auth --config config.toml
```

3. Open the printed URL, grant consent, and paste the redirected `http://localhost/?code=...` URL (or raw code). Talos saves `token.json` with `0600` permissions. Re-run this command whenever you add new services to `[google_mcp].services`.

## Security & Approval Model

- **Read-only enforcement:** Tools without `annotations.readOnlyHint: true` are treated as mutating. When `readonly = true` (globally or per-service), mutating tools are hidden from the model and rejected before contacting Google.
- **Untrusted content framing:** All tool outputs are wrapped in `<untrusted_google_content service="...">...</untrusted_google_content>` with closing tags escaped case-insensitively.
- **Google approvals:** When Google returns MCP `input_required` form elicitation, Talos stores the pending approval in SQLite (`google_mcp_approvals`), posts Google's choices as Telegram inline buttons (`gmcp:<id>:<idx>`), and resumes only after the authorized user responds.
- **Migration from `[calendar]`:** Replace `[calendar]` in `config.toml` with `[google_mcp]` and `calendar_enabled: true` in `channel.yaml` with `google_mcp: [calendar]`.
