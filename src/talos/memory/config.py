"""Dedicated TOML configuration loader and validation for the memory subsystem."""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CONFIG_PATH, AgentConfig, _parse_reasoning

_ACTIVE_HOURS_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


@dataclass(slots=True)
class StorageMemoryConfig:
    dir: str = "Agents/Memory"


@dataclass(slots=True)
class InjectionConfig:
    max_global_lines: int = 100
    max_global_chars: int = 4000
    max_channel_lines: int = 100
    max_channel_chars: int = 4000


@dataclass(slots=True)
class LiveToolsConfig:
    enabled: bool = True
    default_read_global: bool = True
    default_write_global: bool = True
    default_write_channel: bool = True


@dataclass(slots=True)
class DreamConfig:
    enabled: bool = True
    interval_hours: float = 24.0
    active_hours: str = "02:00-05:00"
    min_new_messages: int = 6
    max_messages_per_dream: int = 80
    max_transcript_chars: int = 40000
    max_steps: int = 16
    run_on_new_epoch: bool = False
    model: str | None = None
    base_url: str | None = None
    api_key_env: str = "OPENAI_API_KEY"
    reasoning: str | None = None


@dataclass(slots=True)
class ChannelMemoryPolicy:
    read_global: bool = True
    write_global: bool = True
    write_channel: bool = True
    dream_enabled: bool = True
    dream_focus: str = ""


@dataclass(slots=True)
class MemoryConfig:
    enabled: bool = False
    storage: StorageMemoryConfig = field(default_factory=StorageMemoryConfig)
    injection: InjectionConfig = field(default_factory=InjectionConfig)
    live_tools: LiveToolsConfig = field(default_factory=LiveToolsConfig)
    dream: DreamConfig = field(default_factory=DreamConfig)
    channels: dict[str, ChannelMemoryPolicy] = field(default_factory=dict)

    @property
    def live_tools_active(self) -> bool:
        return self.enabled and self.live_tools.enabled

    @property
    def dream_active(self) -> bool:
        return self.enabled and self.dream.enabled

    def policy_for(self, channel_name: str) -> ChannelMemoryPolicy:
        if channel_name in self.channels:
            return self.channels[channel_name]
        return ChannelMemoryPolicy(
            read_global=self.live_tools.default_read_global,
            write_global=self.live_tools.default_write_global,
            write_channel=self.live_tools.default_write_channel,
            dream_enabled=True,
            dream_focus="",
        )


def resolve_memory_config_path(config_path: Path | str = DEFAULT_CONFIG_PATH) -> Path:
    return Path(config_path).parent / "memory.toml"


DEFAULT_MEMORY_CONFIG_PATH = resolve_memory_config_path()


def resolve_dream_endpoint(dream_cfg: DreamConfig, agent_cfg: AgentConfig | None = None) -> tuple[str, str | None]:
    model = dream_cfg.model or (agent_cfg.model if agent_cfg is not None else "gpt-4o")
    if dream_cfg.base_url is not None:
        base_url: str | None = dream_cfg.base_url
    elif dream_cfg.model is None and agent_cfg is not None:
        base_url = agent_cfg.base_url
    else:
        base_url = None
    return model, base_url


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a table")
    return value


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _require_int(value: Any, label: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must be an integer <= {maximum}")
    return value


def _require_non_negative_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{label} must be non-negative and finite")
    return result


def _require_non_empty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _validate_active_hours(value: Any, label: str) -> str:
    text = _require_non_empty_str(value, label)
    match = _ACTIVE_HOURS_RE.match(text)
    if not match:
        raise ValueError(f"{label} must use HH:MM-HH:MM format")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        raise ValueError(f"{label} contains an invalid time")
    return text


def _normalize_memory_dir(value: Any) -> str:
    raw = _require_non_empty_str(value, "storage.dir")
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        raise ValueError("storage.dir must be a vault-relative path, not an absolute path")
    parts = [part for part in raw.replace("\\", "/").strip("/").split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise ValueError("storage.dir must be a safe vault-relative directory path")
    return "/".join(parts)


def load_memory_config(path: Path | str = DEFAULT_MEMORY_CONFIG_PATH) -> MemoryConfig:
    cfg_path = Path(path)
    if not cfg_path.exists():
        return MemoryConfig(enabled=False)
    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

    enabled = _require_bool(raw.get("enabled", True), "enabled")
    storage_raw = _require_mapping(raw.get("storage", {}), "storage")
    injection_raw = _require_mapping(raw.get("injection", {}), "injection")
    live_raw = _require_mapping(raw.get("live_tools", {}), "live_tools")
    dream_raw = _require_mapping(raw.get("dream", {}), "dream")
    channels_raw = _require_mapping(raw.get("channels", {}), "channels")

    storage = StorageMemoryConfig(dir=_normalize_memory_dir(storage_raw.get("dir", "Agents/Memory")))
    injection = InjectionConfig(
        max_global_lines=_require_int(injection_raw.get("max_global_lines", 100), "injection.max_global_lines"),
        max_global_chars=_require_int(injection_raw.get("max_global_chars", 4000), "injection.max_global_chars"),
        max_channel_lines=_require_int(injection_raw.get("max_channel_lines", 100), "injection.max_channel_lines"),
        max_channel_chars=_require_int(injection_raw.get("max_channel_chars", 4000), "injection.max_channel_chars"),
    )
    live_tools = LiveToolsConfig(
        enabled=_require_bool(live_raw.get("enabled", True), "live_tools.enabled"),
        default_read_global=_require_bool(live_raw.get("default_read_global", True), "live_tools.default_read_global"),
        default_write_global=_require_bool(
            live_raw.get("default_write_global", True), "live_tools.default_write_global"
        ),
        default_write_channel=_require_bool(
            live_raw.get("default_write_channel", True), "live_tools.default_write_channel"
        ),
    )

    model_raw = dream_raw.get("model")
    model = _require_non_empty_str(model_raw, "dream.model") if model_raw is not None else None
    base_url_raw = dream_raw.get("base_url")
    base_url = _require_non_empty_str(base_url_raw, "dream.base_url") if base_url_raw is not None else None
    dream = DreamConfig(
        enabled=_require_bool(dream_raw.get("enabled", True), "dream.enabled"),
        interval_hours=_require_non_negative_float(dream_raw.get("interval_hours", 24.0), "dream.interval_hours"),
        active_hours=_validate_active_hours(dream_raw.get("active_hours", "02:00-05:00"), "dream.active_hours"),
        min_new_messages=_require_int(dream_raw.get("min_new_messages", 6), "dream.min_new_messages", minimum=1),
        max_messages_per_dream=_require_int(
            dream_raw.get("max_messages_per_dream", 80), "dream.max_messages_per_dream", minimum=1
        ),
        max_transcript_chars=_require_int(
            dream_raw.get("max_transcript_chars", 40000), "dream.max_transcript_chars", minimum=500
        ),
        max_steps=_require_int(dream_raw.get("max_steps", 16), "dream.max_steps", minimum=1, maximum=50),
        run_on_new_epoch=_require_bool(dream_raw.get("run_on_new_epoch", False), "dream.run_on_new_epoch"),
        model=model,
        base_url=base_url,
        api_key_env=_require_non_empty_str(dream_raw.get("api_key_env", "OPENAI_API_KEY"), "dream.api_key_env"),
        reasoning=_parse_reasoning(dream_raw.get("reasoning"), "dream.reasoning"),
    )

    channels: dict[str, ChannelMemoryPolicy] = {}
    for ch_name, ch_val in channels_raw.items():
        ch_table = _require_mapping(ch_val, f"channels.{ch_name}")
        focus_raw = ch_table.get("dream_focus", "")
        if not isinstance(focus_raw, str):
            raise ValueError(f"channels.{ch_name}.dream_focus must be a string")
        channels[ch_name] = ChannelMemoryPolicy(
            read_global=_require_bool(
                ch_table.get("read_global", live_tools.default_read_global), f"channels.{ch_name}.read_global"
            ),
            write_global=_require_bool(
                ch_table.get("write_global", live_tools.default_write_global), f"channels.{ch_name}.write_global"
            ),
            write_channel=_require_bool(
                ch_table.get("write_channel", live_tools.default_write_channel), f"channels.{ch_name}.write_channel"
            ),
            dream_enabled=_require_bool(ch_table.get("dream_enabled", True), f"channels.{ch_name}.dream_enabled"),
            dream_focus=focus_raw.strip(),
        )

    return MemoryConfig(
        enabled=enabled,
        storage=storage,
        injection=injection,
        live_tools=live_tools,
        dream=dream,
        channels=channels,
    )
