"""Global TOML configuration and channel YAML/Markdown loaders."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .google_mcp.registry import VALID_GOOGLE_MCP_SERVICES, GoogleMCPConfig, GoogleMCPServiceOverride

_VALID_BACKENDS = ("openai", "openai-compat", "pi")
_VALID_REASONING_LEVELS = ("off", "none", "minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_CONFIG_PATH = Path("config/config.toml")


@dataclass(slots=True)
class StorageConfig:
    db_path: str = "talos.db"


@dataclass(slots=True)
class VaultConfig:
    path: Path = field(default_factory=lambda: Path.cwd())
    channels_dir: str = "Agents/Channels"
    skills_dir: str = "Agents/Skills"
    memory_dir: str = "Agents/Memory"
    attachments_dir: str = "DataLake/imgs"
    ignore_folders: list[str] = field(default_factory=list)


def _parse_reasoning(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    cleaned = value.strip().lower()
    if cleaned not in _VALID_REASONING_LEVELS:
        raise ValueError(f"{label} must be one of: {', '.join(_VALID_REASONING_LEVELS)}")
    return cleaned


def is_within_active_hours(active_hours: str, now_dt: datetime | None = None) -> bool:
    if "-" not in active_hours:
        return True
    start_str, end_str = [part.strip() for part in active_hours.split("-", 1)]
    try:
        sh, sm = [int(x) for x in start_str.split(":", 1)]
        eh, em = [int(x) for x in end_str.split(":", 1)]
    except ValueError:
        return True
    dt = now_dt or datetime.now().astimezone()
    cur_mins = dt.hour * 60 + dt.minute
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    if start_mins <= end_mins:
        return start_mins <= cur_mins <= end_mins
    return cur_mins >= start_mins or cur_mins <= end_mins


@dataclass(slots=True)
class AgentConfig:
    backend: str = "openai"
    model: str = "gpt-4o"
    base_url: str | None = None
    reasoning: str | None = None
    api_key_env: str | None = None

    def resolve_api_key(self) -> str | None:
        """Resolve an API key from api_key_env, OPENAI_API_KEY, or 'local' for custom endpoints."""
        if self.api_key_env:
            value = os.environ.get(self.api_key_env, "").strip()
            if not value:
                raise ValueError(f"Environment variable {self.api_key_env!r} is not set")
            return value
        if self.base_url:
            return os.environ.get("OPENAI_API_KEY", "").strip() or "local"
        return None


@dataclass(slots=True)
class TranscriptionConfig:
    backend: str = "openai"
    model: str = "gpt-4o-mini-transcribe"
    device: str = "auto"


@dataclass(slots=True)
class TelegramConfig:
    allowed_user_id: int = 0
    chat_id: int = 0


@dataclass(slots=True)
class GranolaConfig:
    poll_interval_minutes: float = 5.0
    allowed_folder_ids: list[str] = field(default_factory=list)
    save_folder: str = "Granola"


@dataclass(slots=True)
class ZoteroConfig:
    poll_interval_minutes: float = 360.0


@dataclass(slots=True)
class LoggingConfig:
    trace_retention_days: int = 30
    pi_session_dir: str | None = None
    openai_store: bool = False

    def resolve_pi_session_dir(self, db_path: str | Path) -> Path | None:
        if not self.pi_session_dir:
            return None
        raw = Path(self.pi_session_dir).expanduser()
        return raw if raw.is_absolute() else (Path(db_path).resolve().parent / raw)


@dataclass(slots=True)
class Config:
    timezone: str | None = None
    storage: StorageConfig = field(default_factory=StorageConfig)
    vault: VaultConfig = field(default_factory=VaultConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    transcription: TranscriptionConfig = field(default_factory=TranscriptionConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    granola: GranolaConfig = field(default_factory=GranolaConfig)
    zotero: ZoteroConfig = field(default_factory=ZoteroConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    google_mcp: GoogleMCPConfig = field(default_factory=GoogleMCPConfig)


@dataclass(slots=True)
class ChannelConfig:
    name: str
    title: str
    topic_id: int | None = None
    bot_token_env: str | None = None
    exclude_folders: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    system_prompt: str = ""
    heartbeat_interval_hours: float | None = None
    heartbeat_active_hours: str = "09:00-21:30"
    zotero_group_id: str | None = None
    google_mcp: list[str] = field(default_factory=list)
    max_tool_steps: int = 8
    history_messages: int = 20
    agent_backend: str | None = None
    agent_model: str | None = None
    agent_reasoning: str | None = None
    pi_context_window: int | None = None
    pi_max_output_tokens: int | None = None
    pi_timeout_seconds: int | None = None
    paper_analysis_model: str | None = None
    paper_analysis_provider: str = "openai"
    paper_analysis_reasoning: str | None = None
    paper_analysis_prompt: str = ""

    def effective_pi_limits(self) -> tuple[int, int, int]:
        """Return resolved (context_window, max_output_tokens, timeout_seconds)."""
        context_window = self.pi_context_window or 131072
        max_output_tokens = self.pi_max_output_tokens or (16384 if self.zotero_group_id else 8192)
        timeout_seconds = self.pi_timeout_seconds or (900 if self.zotero_group_id else 330)
        return context_window, max_output_tokens, timeout_seconds


@dataclass(slots=True)
class SkillSpec:
    name: str
    path: str
    content: str


def normalize_rel_path(rel_path: str) -> str:
    cleaned = rel_path.strip().replace("\\", "/").strip("/")
    return "" if cleaned in ("", ".") else cleaned


def _parse_service_list(raw: Any, label: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of Google MCP service names")
    services: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label} entries must be non-empty strings")
        name = item.strip().lower()
        if name not in VALID_GOOGLE_MCP_SERVICES:
            valid = ", ".join(sorted(VALID_GOOGLE_MCP_SERVICES))
            raise ValueError(f"Unknown Google MCP service '{name}' in {label}. Valid services: {valid}")
        if name not in services:
            services.append(name)
    return services


def _parse_google_mcp_config(raw: Any) -> GoogleMCPConfig:
    if not isinstance(raw, dict):
        raise ValueError("[google_mcp] must be a table")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("google_mcp.enabled must be a boolean")
    readonly = raw.get("readonly", False)
    if not isinstance(readonly, bool):
        raise ValueError("google_mcp.readonly must be a boolean")
    credentials_dir_raw = raw.get("credentials_dir", "/data/google-workspace-mcp")
    if not isinstance(credentials_dir_raw, str) or not credentials_dir_raw.strip():
        raise ValueError("google_mcp.credentials_dir must be a non-empty string")
    approval_ttl = raw.get("approval_ttl_minutes", 15)
    if isinstance(approval_ttl, bool) or not isinstance(approval_ttl, int) or approval_ttl < 1:
        raise ValueError("google_mcp.approval_ttl_minutes must be a positive integer")
    timeout_seconds = raw.get("timeout_seconds", 30)
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
        raise ValueError("google_mcp.timeout_seconds must be a positive integer")
    services = _parse_service_list(raw.get("services", []), "google_mcp.services")

    overrides_raw = raw.get("service_overrides", {})
    if not isinstance(overrides_raw, dict):
        raise ValueError("google_mcp.service_overrides must be a table")
    service_overrides: dict[str, GoogleMCPServiceOverride] = {}
    for svc_key, svc_val in overrides_raw.items():
        svc_name = str(svc_key).strip().lower()
        if svc_name not in VALID_GOOGLE_MCP_SERVICES:
            valid = ", ".join(sorted(VALID_GOOGLE_MCP_SERVICES))
            raise ValueError(
                f"Unknown Google MCP service '{svc_name}' in google_mcp.service_overrides. Valid services: {valid}"
            )
        if not isinstance(svc_val, dict):
            raise ValueError(f"google_mcp.service_overrides.{svc_name} must be a table")
        ov_readonly = svc_val.get("readonly")
        if ov_readonly is not None and not isinstance(ov_readonly, bool):
            raise ValueError(f"google_mcp.service_overrides.{svc_name}.readonly must be a boolean")
        ov_url_raw = svc_val.get("url")
        ov_url: str | None = None
        if ov_url_raw is not None:
            if not isinstance(ov_url_raw, str) or not ov_url_raw.strip():
                raise ValueError(f"google_mcp.service_overrides.{svc_name}.url must be a valid https URL")
            ov_url = ov_url_raw.strip()
            parsed = urlparse(ov_url)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError(f"google_mcp.service_overrides.{svc_name}.url must be a valid https URL")
        ov_scopes_raw = svc_val.get("scopes")
        ov_scopes: list[str] | None = None
        if ov_scopes_raw is not None:
            if (
                not isinstance(ov_scopes_raw, list)
                or not ov_scopes_raw
                or not all(isinstance(s, str) and s.strip() for s in ov_scopes_raw)
            ):
                raise ValueError(f"google_mcp.service_overrides.{svc_name}.scopes must be a non-empty list of strings")
            ov_scopes = [s.strip() for s in ov_scopes_raw]
        service_overrides[svc_name] = GoogleMCPServiceOverride(readonly=ov_readonly, url=ov_url, scopes=ov_scopes)

    return GoogleMCPConfig(
        enabled=enabled,
        credentials_dir=credentials_dir_raw.strip(),
        services=services,
        readonly=readonly,
        approval_ttl_minutes=approval_ttl,
        timeout_seconds=timeout_seconds,
        service_overrides=service_overrides,
    )


def load_config(config_path: Path | str = DEFAULT_CONFIG_PATH) -> Config:
    path = Path(config_path)
    if not path.exists():
        return Config()
    raw: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    timezone = raw.get("timezone")
    if timezone is not None:
        if not isinstance(timezone, str):
            raise ValueError("timezone must be an IANA timezone name")
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Invalid timezone: {timezone!r}") from exc
    storage_raw = raw.get("storage", {})
    vault_raw = raw.get("vault", {})
    agent_raw = raw.get("agent", {})
    agent_backend = str(agent_raw.get("backend", "openai"))
    if agent_backend not in _VALID_BACKENDS:
        raise ValueError("agent.backend is invalid")
    api_key_env_raw = agent_raw.get("api_key_env")
    if api_key_env_raw is not None and (not isinstance(api_key_env_raw, str) or not api_key_env_raw.strip()):
        raise ValueError("agent.api_key_env must be a non-empty string")
    trans_raw = raw.get("transcription", {})
    tg_raw = raw.get("telegram", {})
    granola_raw = raw.get("granola", {})
    zotero_raw = raw.get("zotero", {})
    logging_raw = raw.get("logging", {})
    google_mcp_cfg = _parse_google_mcp_config(raw.get("google_mcp", {}))

    trace_retention_days = logging_raw.get("trace_retention_days", 30)
    if isinstance(trace_retention_days, bool) or not isinstance(trace_retention_days, int):
        raise ValueError("logging.trace_retention_days must be an integer")
    pi_session_dir_raw = logging_raw.get("pi_session_dir")
    if pi_session_dir_raw is not None and (not isinstance(pi_session_dir_raw, str) or not pi_session_dir_raw.strip()):
        raise ValueError("logging.pi_session_dir must be a non-empty string")
    openai_store = logging_raw.get("openai_store", False)
    if not isinstance(openai_store, bool):
        raise ValueError("logging.openai_store must be a boolean")

    def non_negative_interval(value: Any, name: str) -> float:
        interval = float(value)
        if not math.isfinite(interval) or interval < 0:
            raise ValueError(f"{name} must be non-negative and finite")
        return interval

    return Config(
        timezone=timezone,
        storage=StorageConfig(db_path=str(storage_raw.get("db_path", "talos.db"))),
        vault=VaultConfig(
            path=Path(str(vault_raw.get("path", Path.cwd()))).expanduser().resolve(),
            channels_dir=normalize_rel_path(str(vault_raw.get("channels_dir", "Agents/Channels"))),
            skills_dir=normalize_rel_path(str(vault_raw.get("skills_dir", "Agents/Skills"))),
            attachments_dir=normalize_rel_path(str(vault_raw.get("attachments_dir", "DataLake/imgs"))),
            ignore_folders=[normalize_rel_path(str(f)) for f in vault_raw.get("ignore_folders", []) if str(f).strip()],
        ),
        agent=AgentConfig(
            backend=agent_backend,
            model=str(agent_raw.get("model", "gpt-4o")),
            base_url=str(agent_raw["base_url"]) if agent_raw.get("base_url") else None,
            reasoning=_parse_reasoning(agent_raw.get("reasoning"), "agent.reasoning"),
            api_key_env=api_key_env_raw.strip() if api_key_env_raw is not None else None,
        ),
        transcription=TranscriptionConfig(
            backend=str(trans_raw.get("backend", "openai")),
            model=str(trans_raw.get("model", "gpt-4o-mini-transcribe")),
            device=str(trans_raw.get("device", "auto")),
        ),
        telegram=TelegramConfig(
            allowed_user_id=int(tg_raw.get("allowed_user_id", 0)),
            chat_id=int(tg_raw.get("chat_id", 0)),
        ),
        granola=GranolaConfig(
            poll_interval_minutes=non_negative_interval(
                granola_raw.get("poll_interval_minutes", 5), "granola.poll_interval_minutes"
            ),
            allowed_folder_ids=[str(f) for f in granola_raw.get("allowed_folder_ids", [])],
            save_folder=normalize_rel_path(str(granola_raw.get("save_folder", "Granola"))),
        ),
        zotero=ZoteroConfig(
            poll_interval_minutes=non_negative_interval(
                zotero_raw.get("poll_interval_minutes", 360), "zotero.poll_interval_minutes"
            ),
        ),
        logging=LoggingConfig(
            trace_retention_days=trace_retention_days,
            pi_session_dir=pi_session_dir_raw.strip() if pi_session_dir_raw is not None else None,
            openai_store=openai_store,
        ),
        google_mcp=google_mcp_cfg,
    )


def load_channels(vault_cfg: VaultConfig) -> dict[str, ChannelConfig]:
    channels_root = (vault_cfg.path / vault_cfg.channels_dir).resolve()
    if not channels_root.exists():
        return {}
    channels: dict[str, ChannelConfig] = {}
    for entry in sorted(channels_root.iterdir()):
        if not entry.is_dir():
            continue
        yaml_file = entry / "channel.yaml"
        if not yaml_file.exists():
            continue
        data = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
        system_file = entry / "SYSTEM.md"
        system_prompt = system_file.read_bytes().decode("utf-8") if system_file.exists() else ""
        analysis_file = entry / "PAPER_ANALYSIS.md"
        paper_analysis_prompt = analysis_file.read_bytes().decode("utf-8") if analysis_file.exists() else ""
        exclude_raw = data.get("exclude_folders")
        if exclude_raw is not None and isinstance(exclude_raw, list):
            exclude_folders = [
                normalize_rel_path(str(f))
                for f in exclude_raw
                if normalize_rel_path(str(f)) and normalize_rel_path(str(f)) != "*"
            ]
        else:
            exclude_folders = []
        skills_raw = data.get("skills")
        skills = [str(s).strip() for s in skills_raw if str(s).strip()] if isinstance(skills_raw, list) else []
        topic_id = int(data["topic_id"]) if data.get("topic_id") is not None else None
        bot_token_env = str(data["bot_token_env"]).strip() if data.get("bot_token_env") else None
        hb_raw = data.get("heartbeat")
        hb_dict = hb_raw if isinstance(hb_raw, dict) else {}
        hb_interval = float(hb_dict["interval_hours"]) if hb_dict.get("interval_hours") is not None else None
        hb_active = str(hb_dict.get("active_hours") or "09:00-21:30").strip()
        zotero_group_id = str(data["zotero_group_id"]).strip() if data.get("zotero_group_id") else None
        google_mcp_services = _parse_service_list(data.get("google_mcp"), f"Channel '{entry.name}' google_mcp")
        agent_backend = data.get("agent_backend")
        agent_model = data.get("agent_model")
        paper_analysis_model = data.get("paper_analysis_model")
        if paper_analysis_model is not None:
            if not isinstance(paper_analysis_model, str) or not paper_analysis_model.strip():
                raise ValueError(f"Channel '{entry.name}' paper_analysis_model must be a non-empty string")
            paper_analysis_model = paper_analysis_model.strip()
        provider = data.get("paper_analysis_provider", "openai")
        if not isinstance(provider, str) or provider not in ("openai", "google", "anthropic"):
            raise ValueError(f"Channel '{entry.name}' paper_analysis_provider must be openai, google, or anthropic")
        paper_analysis_reasoning = _parse_reasoning(
            data.get("paper_analysis_reasoning"), f"Channel '{entry.name}' paper_analysis_reasoning"
        )
        allowed_reasoning = {
            "google": ("minimal", "low", "medium", "high"),
            "anthropic": ("low", "medium", "high", "xhigh", "max"),
        }
        if provider in allowed_reasoning and paper_analysis_reasoning is not None:
            if paper_analysis_reasoning not in allowed_reasoning[provider]:
                raise ValueError(f"Channel '{entry.name}' paper_analysis_reasoning is invalid for {provider}")
        agent_reasoning = _parse_reasoning(data.get("agent_reasoning"), f"Channel '{entry.name}' agent_reasoning")
        if agent_backend is not None and agent_backend not in _VALID_BACKENDS:
            raise ValueError(f"Channel '{entry.name}' agent_backend is invalid")
        if agent_model is not None and (not isinstance(agent_model, str) or agent_backend is None):
            raise ValueError(f"Channel '{entry.name}' agent_model requires an agent_backend and must be a string")
        max_tool_steps = data.get("max_tool_steps", 40 if zotero_group_id else 8)
        if isinstance(max_tool_steps, bool) or not isinstance(max_tool_steps, int) or not 1 <= max_tool_steps <= 100:
            raise ValueError(f"Channel '{entry.name}' max_tool_steps must be an integer between 1 and 100")
        history_messages = data.get("history_messages", 20)
        if (
            isinstance(history_messages, bool)
            or not isinstance(history_messages, int)
            or not 0 <= history_messages <= 200
        ):
            raise ValueError(f"Channel '{entry.name}' history_messages must be an integer between 0 and 200")
        pi_limits = {key: data.get(key) for key in ("pi_context_window", "pi_max_output_tokens", "pi_timeout_seconds")}
        for key, value in pi_limits.items():
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ValueError(f"Channel '{entry.name}' {key} must be a positive integer")
        channel_cfg = ChannelConfig(
            name=entry.name,
            title=str(data.get("title", entry.name)),
            topic_id=topic_id,
            bot_token_env=bot_token_env,
            exclude_folders=exclude_folders,
            skills=skills,
            system_prompt=system_prompt,
            heartbeat_interval_hours=hb_interval,
            heartbeat_active_hours=hb_active,
            zotero_group_id=zotero_group_id,
            google_mcp=google_mcp_services,
            max_tool_steps=max_tool_steps,
            history_messages=history_messages,
            agent_backend=agent_backend,
            agent_model=agent_model,
            agent_reasoning=agent_reasoning,
            pi_context_window=pi_limits["pi_context_window"],
            pi_max_output_tokens=pi_limits["pi_max_output_tokens"],
            pi_timeout_seconds=pi_limits["pi_timeout_seconds"],
            paper_analysis_model=paper_analysis_model,
            paper_analysis_provider=provider,
            paper_analysis_reasoning=paper_analysis_reasoning,
            paper_analysis_prompt=paper_analysis_prompt,
        )
        context_window, output_tokens, _ = channel_cfg.effective_pi_limits()
        if output_tokens >= context_window:
            raise ValueError(f"Channel '{entry.name}' pi_max_output_tokens must be smaller than pi_context_window")
        channels[entry.name] = channel_cfg
    return channels
