from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
import yaml
from dotenv import load_dotenv

from .agent import AgentRunner, ConversationStore
from .config import DEFAULT_CONFIG_PATH, Config, load_channels, load_config
from .google_mcp.auth import GoogleMCPError, GoogleOAuthTokenStore
from .granola import GranolaClient
from .memory.config import load_memory_config, resolve_dream_endpoint, resolve_memory_config_path
from .memory.dream import DreamRunner
from .memory.state import MemoryDreamStateStore
from .poll_status import read_granola_conflicts, read_poll_status, status_for
from .service import run_service

app = typer.Typer(help="Talos: Multi-channel personal agent for Obsidian Sync, Telegram, and Granola.")
channel_app = typer.Typer(help="Manage vault channels.")
skill_app = typer.Typer(help="Manage vault skills.")
granola_app = typer.Typer(help="Manage Granola folders and sync.")
traces_app = typer.Typer(help="Inspect and prune agent execution traces.")
memory_app = typer.Typer(help="Manage agent memory and offline dreaming.")
google_mcp_app = typer.Typer(help="Manage Google Workspace MCP authorization.")

app.add_typer(channel_app, name="channel")
app.add_typer(skill_app, name="skill")
app.add_typer(granola_app, name="granola")
app.add_typer(traces_app, name="traces")
app.add_typer(memory_app, name="memory")
app.add_typer(google_mcp_app, name="google-mcp")

ConfigOption = Annotated[Path, typer.Option("--config", help="Path to config.toml.")]


@app.command("status")
def status_cmd(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Show local polling health without changing the database."""
    config = load_config(config_path)
    records = read_poll_status(Path(config.storage.db_path))
    for name, interval, key in (
        ("granola", config.granola.poll_interval_minutes, "GRANOLA_API_KEY"),
        ("zotero", config.zotero.poll_interval_minutes, "ZOTERO_API_KEY"),
    ):
        record = records.get(name)
        state = status_for(record, enabled=interval > 0, credentials=bool(os.environ.get(key, "").strip()))
        typer.echo(f"{name}: {state}")
        if record:
            for field in ("last_attempt", "last_success", "last_count", "error_category"):
                if record[field] is not None:
                    typer.echo(f"  {field}: {record[field]}")
        if name == "granola":
            for path in read_granola_conflicts(Path(config.storage.db_path)):
                typer.echo(f"  needs review: {path}")


DEFAULT_CONFIG_TOML = """# Optional IANA timezone for the Talos service; omit to use the system timezone.
# timezone = "Asia/Bangkok"

[storage]
db_path = "talos.db"

[vault]
path = "{vault_path}"
channels_dir = "Agents/Channels"
skills_dir = "Agents/Skills"
attachments_dir = "DataLake/imgs"

[agent]
backend = "openai"
model = "gpt-4o"

[transcription]
backend = "openai"
model = "gpt-4o-mini-transcribe"
device = "auto"

[telegram]
allowed_user_id = 0
chat_id = 0

[granola]
# Polling interval in minutes; 0 disables polling.
poll_interval_minutes = 5
allowed_folder_ids = []
save_folder = "Granola"

[zotero]
# Polling interval in minutes; 0 disables polling.
poll_interval_minutes = 360

[logging]
trace_retention_days = 30
# pi_session_dir = "pi-sessions"
openai_store = false

[google_mcp]
enabled = false
credentials_dir = "/data/google-workspace-mcp"
services = []
readonly = false
approval_ttl_minutes = 15
timeout_seconds = 30
"""


@app.command("init")
def init_cmd(
    vault_path: Annotated[Path, typer.Option("--vault", help="Path to the Obsidian vault.")] = Path("."),
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Initialize config.toml and the vault's .agents/channels and .agents/skills directories."""
    resolved_vault = vault_path.expanduser().resolve()
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            DEFAULT_CONFIG_TOML.format(vault_path=resolved_vault.as_posix()),
            encoding="utf-8",
        )
        typer.echo(f"Created {config_path}")
    cfg = load_config(config_path)
    channels_dir = cfg.vault.path / cfg.vault.channels_dir
    skills_dir = cfg.vault.path / cfg.vault.skills_dir
    channels_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)
    typer.echo(f"Initialized vault directories in {cfg.vault.path}")


@channel_app.command("add")
def channel_add(
    name: Annotated[str, typer.Argument(help="Channel slug name (e.g. health-sport).")],
    title: Annotated[str | None, typer.Option("--title", help="Human-readable channel title.")] = None,
    topic_id: Annotated[int | None, typer.Option("--topic-id", help="Telegram Forum Topic ID.")] = None,
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Create a new channel directory with channel.yaml and SYSTEM.md."""
    cfg = load_config(config_path)
    channel_dir = (cfg.vault.path / cfg.vault.channels_dir / name).resolve()
    channel_dir.mkdir(parents=True, exist_ok=True)
    yaml_data: dict[str, object] = {
        "title": title or name,
        "skills": [],
    }
    if topic_id is not None:
        yaml_data["topic_id"] = topic_id
    yaml_path = channel_dir / "channel.yaml"
    yaml_path.write_text(yaml.safe_dump(yaml_data, sort_keys=False), encoding="utf-8")

    system_path = channel_dir / "SYSTEM.md"
    if not system_path.exists():
        system_path.write_text("", encoding="utf-8")
    typer.echo(f"Created channel '{name}' at {channel_dir}")


@channel_app.command("list")
def channel_list(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """List all configured channels in the vault."""
    cfg = load_config(config_path)
    channels = load_channels(cfg.vault)
    if not channels:
        typer.echo("No channels configured.")
        return
    for ch in channels.values():
        skills_str = ", ".join(ch.skills) if ch.skills else "none"
        zotero_suffix = f" zotero_group_id={ch.zotero_group_id}" if ch.zotero_group_id else ""
        typer.echo(f"- {ch.name} ({ch.title}): topic_id={ch.topic_id} skills=[{skills_str}]{zotero_suffix}")


@skill_app.command("add")
def skill_add(
    name: Annotated[str, typer.Argument(help="Skill slug name (e.g. examen).")],
    description: Annotated[str, typer.Option("--description", help="Brief skill description.")] = "Custom vault skill.",
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Scaffold a new SKILL.md in the vault's skills directory."""
    cfg = load_config(config_path)
    skill_dir = (cfg.vault.path / cfg.vault.skills_dir / name).resolve()
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.exists():
        skill_file.write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\n{description}\n",
            encoding="utf-8",
        )
    typer.echo(f"Created skill '{name}' at {skill_file}")


@granola_app.command("retry-conflict")
def granola_retry_conflict(
    path: Annotated[str, typer.Argument(help="Vault-relative path of the conflicted note.")],
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Retry a conflict on the next poll without overwriting the note."""
    config = load_config(config_path)
    store = ConversationStore(config.storage.db_path)
    matches = [item for item in store.granola_conflicts() if item["rel_path"] == path]
    if len(matches) != 1:
        raise typer.BadParameter("Expected exactly one conflict for that vault-relative path.")
    store.clear_granola_conflict(matches[0]["event_id"])
    typer.echo("Conflict queued for a safe retry on the next poll; the note was not changed.")


@granola_app.command("folders")
def granola_folders() -> None:
    """List Granola folders and their IDs."""
    client = GranolaClient()
    folders = client.list_folders()
    if not folders:
        typer.echo("No Granola folders found.")
        return
    for folder in folders:
        typer.echo(f"- {folder.get('id')}: {folder.get('name') or folder.get('title')}")


@granola_app.command("sync")
def granola_sync(
    limit: Annotated[int | None, typer.Option("--limit", help="Max recent notes to sync (default: all).")] = None,
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Pull Granola notes and transcripts directly into the vault."""
    from .granola import process_granola_event

    cfg = load_config(config_path)
    client = GranolaClient()
    folder_ids = cfg.granola.allowed_folder_ids or [None]
    synced: list[str] = []
    for fid in folder_ids:
        for item in client.list_notes(limit=limit, folder_id=fid):
            nid = str(item.get("id", ""))
            if nid:
                saved = process_granola_event(nid, cfg, client)
                synced.append(saved)
    typer.echo(f"Synced {len(synced)} Granola note(s) to {cfg.granola.save_folder}.")


@app.command("serve")
def serve_cmd(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
) -> None:
    """Start the Talos channel and polling service."""
    cfg = load_config(config_path)
    mem_cfg = load_memory_config(resolve_memory_config_path(config_path))
    cfg.vault.memory_dir = mem_cfg.storage.dir
    apply_timezone(cfg.timezone)
    store = ConversationStore(cfg.storage.db_path)
    runner = AgentRunner(
        cfg.agent,
        store,
        timezone=cfg.timezone,
        logging_cfg=cfg.logging,
        memory_cfg=mem_cfg,
        google_mcp_cfg=cfg.google_mcp,
        authorized_user_id=cfg.telegram.allowed_user_id,
    )
    asyncio.run(run_service(cfg, store, runner, memory_cfg=mem_cfg))


def apply_timezone(timezone: str | None) -> None:
    """Apply the configured timezone to the Talos process only."""
    if timezone is None:
        return
    if not hasattr(time, "tzset"):
        raise RuntimeError("Configured timezone requires time.tzset support")
    os.environ["TZ"] = timezone
    time.tzset()


_SINCE_RE = re.compile(r"^(\d+)([mhd])$")


def _resolve_trace_store(
    config_path: Path, db_path: Path | None, *, read_only: bool
) -> tuple[Config, ConversationStore]:
    cfg = load_config(config_path)
    target = str(db_path) if db_path is not None else cfg.storage.db_path
    try:
        store = ConversationStore(target, read_only=read_only)
    except FileNotFoundError as exc:
        typer.echo(f"Database not found: {target}", err=True)
        raise typer.Exit(code=1) from exc
    return cfg, store


def _parse_since(since: str | None, timezone: str | None) -> float | None:
    if since is None:
        return None
    match = _SINCE_RE.match(since.strip())
    if match:
        amount = int(match.group(1))
        unit = {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
        return time.time() - amount * unit
    try:
        dt = datetime.fromisoformat(since.strip())
    except ValueError as exc:
        typer.echo(f"Invalid --since value: {since!r}", err=True)
        raise typer.Exit(code=1) from exc
    if dt.tzinfo is None:
        tz = ZoneInfo(timezone) if timezone else datetime.now().astimezone().tzinfo
        dt = dt.replace(tzinfo=tz)
    return dt.timestamp()


@traces_app.command("list")
def traces_list(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    db_path: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
    channel: Annotated[str | None, typer.Option("--channel", help="Filter by channel.")] = None,
    status: Annotated[str | None, typer.Option("--status", help="Filter by status.")] = None,
    backend: Annotated[str | None, typer.Option("--backend", help="Filter by backend.")] = None,
    since: Annotated[str | None, typer.Option("--since", help="Duration (30m, 12h, 7d) or ISO-8601.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Maximum traces to show.")] = 20,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """List recent agent execution traces."""
    if limit < 1:
        typer.echo("Invalid --limit value: must be >= 1", err=True)
        raise typer.Exit(code=1)
    cfg, store = _resolve_trace_store(config_path, db_path, read_only=True)
    since_ts = _parse_since(since, cfg.timezone)
    rows = store.list_traces(channel=channel, status=status, backend=backend, since_ts=since_ts, limit=limit)
    if json_output:
        typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        typer.echo("No traces found.")
        return
    for row in rows:
        err = f" | {row['error_summary']}" if row["error_summary"] else ""
        typer.echo(
            f"{row['trace_id']} | {row['created_at']} | {row['channel']} | "
            f"{row['backend']}/{row['model']} | {row['status']} | {row['duration_seconds']:.2f}s{err}"
        )


@traces_app.command("show")
def traces_show(
    trace_id: Annotated[str, typer.Argument(help="Trace ID to inspect.")],
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    db_path: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
    full: Annotated[bool, typer.Option("--full", help="Disable display truncation.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Show the complete chronological timeline for a trace."""
    _, store = _resolve_trace_store(config_path, db_path, read_only=True)
    detail = store.get_trace(trace_id)
    if detail is None:
        typer.echo(f"Trace not found: {trace_id}", err=True)
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(json.dumps(detail, ensure_ascii=False, indent=2))
        return
    tr = detail["trace"]
    typer.echo(
        f"Trace {tr['trace_id']} ({tr['kind']}) | {tr['channel']} | {tr['backend']}/{tr['model']} | "
        f"{tr['status']} | {tr['duration_seconds']:.2f}s | {tr['created_at']}"
    )
    if tr["session_path"]:
        typer.echo(f"Session: {tr['session_path']}")
    if tr["error_summary"]:
        typer.echo(f"Error: {tr['error_summary']}")
    for ev in detail["events"]:
        raw = json.dumps(ev["payload"], ensure_ascii=False)
        body = raw if full or len(raw) <= 400 else raw[:400] + "..."
        typer.echo(f"  [{ev['seq']}] {ev['kind']}: {body}")
    for mc in detail["model_calls"]:
        typer.echo(
            f"  [model_call] {mc['purpose']} ({mc['backend']}/{mc['model']}) -> {mc['status']} ({mc['duration_seconds']:.2f}s)"
        )
        sys_prompt = mc["request"].get("system_prompt")
        if isinstance(sys_prompt, str) and sys_prompt:
            sp_view = sys_prompt if full or len(sys_prompt) <= 200 else sys_prompt[:200] + "..."
            typer.echo(f"    system_prompt: {sp_view}")
    for tl in detail["tool_logs"]:
        flag = " ERROR" if tl["is_error"] else ""
        dur = f" ({tl['duration_ms']:.1f}ms)" if tl["duration_ms"] is not None else ""
        typer.echo(f"  [tool]{flag} {tl['tool_name']}{dur} args={tl['args_json']} -> {tl['result_preview']}")


@traces_app.command("prune")
def traces_prune(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    db_path: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
    days: Annotated[int | None, typer.Option("--days", help="Retention days override.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Report counts without deleting.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Prune expired traces and Pi session files."""
    cfg, store = _resolve_trace_store(config_path, db_path, read_only=dry_run)
    retention = cfg.logging.trace_retention_days if days is None else days
    if retention < 1:
        typer.echo("Invalid --days value: must be >= 1", err=True)
        raise typer.Exit(code=1)
    sess_dir = cfg.logging.resolve_pi_session_dir(store.db_path)
    counts = store.prune_traces(retention, dry_run=dry_run, session_dir=sess_dir)
    if json_output:
        typer.echo(json.dumps(counts, ensure_ascii=False, indent=2))
        return
    prefix = "[dry-run] " if dry_run else ""
    typer.echo(
        f"{prefix}Pruned {counts['traces']} traces, {counts['trace_events']} events, "
        f"{counts['model_calls']} model calls, {counts['tool_logs']} tool logs, {counts['session_files']} session files."
    )


@memory_app.command("status")
def memory_status(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    memory_config_path: Annotated[
        Path | None, typer.Option("--memory-config", help="Override path to memory.toml.")
    ] = None,
) -> None:
    """Show memory configuration and dreaming watermark status."""
    cfg = load_config(config_path)
    mem_path = memory_config_path or resolve_memory_config_path(config_path)
    mem_cfg = load_memory_config(mem_path)
    if not mem_cfg.enabled:
        typer.echo(f"Memory system is disabled ({mem_path}).")
        return
    dream_model, _ = resolve_dream_endpoint(mem_cfg.dream, cfg.agent)
    typer.echo(f"Memory enabled | dir={mem_cfg.storage.dir} | dream_model={dream_model}")
    if not Path(cfg.storage.db_path).exists():
        typer.echo("No dream runs recorded yet.")
        return
    state_store = MemoryDreamStateStore(cfg.storage.db_path)
    states = state_store.list_states()
    if not states:
        typer.echo("No dream runs recorded yet.")
        return
    for st in states:
        err_part = f" error={st.last_error}" if st.last_error else ""
        typer.echo(
            f"- {st.scope}: status={st.last_status} last_msg_id={st.last_message_id} "
            f"last_dream_at={st.last_dream_at or 'never'}{err_part}"
        )


@memory_app.command("dream")
def memory_dream(
    channel: Annotated[str | None, typer.Option("--channel", help="Dream a specific channel by name.")] = None,
    global_only: Annotated[bool, typer.Option("--global", help="Run global memory dreaming only.")] = False,
    backfill: Annotated[
        bool, typer.Option("--backfill", help="Process channel transcripts from message id 0.")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Force global dream even if channel hash is unchanged.")
    ] = False,
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    memory_config_path: Annotated[
        Path | None, typer.Option("--memory-config", help="Override path to memory.toml.")
    ] = None,
) -> None:
    """Run offline memory dreaming for a channel, global memory, or all channels."""
    cfg = load_config(config_path)
    mem_path = memory_config_path or resolve_memory_config_path(config_path)
    mem_cfg = load_memory_config(mem_path)
    if not mem_cfg.dream_active:
        typer.echo("Memory dreaming is disabled.", err=True)
        raise typer.Exit(code=1)
    channels = load_channels(cfg.vault)
    conv_store = ConversationStore(cfg.storage.db_path)
    runner = DreamRunner(cfg.vault.path, mem_cfg, conv_store, logging_cfg=cfg.logging, agent_cfg=cfg.agent)
    if global_only:
        res = runner.run_global_dream(channels, force=force)
        typer.echo(f"{res.scope} [{res.status}]: {res.summary}")
        return
    if channel is not None:
        if channel not in channels:
            typer.echo(f"Channel not found: {channel}", err=True)
            raise typer.Exit(code=1)
        res = runner.run_channel_dream(channels[channel], backfill=backfill)
        typer.echo(f"{res.scope} [{res.status}]: {res.summary}")
        return
    for ch in channels.values():
        res = runner.run_channel_dream(ch, backfill=backfill)
        typer.echo(f"{res.scope} [{res.status}]: {res.summary}")
    g_res = runner.run_global_dream(channels, force=force)
    typer.echo(f"{g_res.scope} [{g_res.status}]: {g_res.summary}")


def _extract_oauth_code(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(cleaned)
        codes = urllib.parse.parse_qs(parsed.query).get("code")
        if not codes or not codes[0].strip():
            raise ValueError("Redirect URL does not contain a 'code' query parameter.")
        return codes[0].strip()
    if not cleaned:
        raise ValueError("Authorization code cannot be empty.")
    return cleaned


@google_mcp_app.command("auth")
def google_mcp_auth_cmd(
    config_path: ConfigOption = DEFAULT_CONFIG_PATH,
    code: Annotated[str | None, typer.Option("--code", help="OAuth authorization code or redirect URL.")] = None,
    redirect_uri: Annotated[str, typer.Option("--redirect-uri", help="OAuth redirect URI.")] = "http://localhost",
) -> None:
    """Authorize Google Workspace MCP for the services enabled in config.toml."""
    cfg = load_config(config_path)
    token_store = GoogleOAuthTokenStore(
        cfg.google_mcp.credentials_dir,
        scopes=cfg.google_mcp.enabled_scopes(),
        timeout_seconds=cfg.google_mcp.timeout_seconds,
    )
    try:
        auth_url = token_store.build_authorization_url(redirect_uri=redirect_uri)
    except GoogleMCPError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Open this URL in a browser to authorize ({', '.join(cfg.google_mcp.services)}):\n{auth_url}")
    raw_input = code if code is not None else typer.prompt("Paste the authorization code or redirected URL")
    try:
        extracted = _extract_oauth_code(raw_input)
        result = token_store.exchange_code(extracted, redirect_uri=redirect_uri)
    except (ValueError, GoogleMCPError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Saved OAuth token to {result['token_path']} ({len(result['scopes'])} scope(s)).")


def cli() -> None:
    load_dotenv()
    app()


if __name__ == "__main__":  # pragma: no cover
    cli()
