from __future__ import annotations

from pathlib import Path

import pytest

from talos.memory.config import (
    ChannelMemoryPolicy,
    DreamConfig,
    MemoryConfig,
    load_memory_config,
    resolve_memory_config_path,
)


def test_missing_memory_toml_returns_disabled_config(tmp_path: Path) -> None:
    cfg = load_memory_config(tmp_path / "memory.toml")
    assert cfg.enabled is False
    assert resolve_memory_config_path(tmp_path / "config.toml") == tmp_path / "memory.toml"


def test_memory_example_toml_parses_cleanly() -> None:
    cfg = load_memory_config(Path("config/memory.example.toml"))
    assert cfg.enabled is True
    assert cfg.storage.dir == "Agents/Memory"
    assert cfg.injection.max_global_lines == 100
    assert cfg.injection.max_global_chars == 4000
    assert cfg.injection.max_channel_lines == 100
    assert cfg.injection.max_channel_chars == 4000
    assert cfg.live_tools.default_read_global is True
    assert cfg.live_tools.default_write_global is True
    assert cfg.live_tools.default_write_channel is True
    assert cfg.dream.max_messages_per_dream == 80
    assert cfg.dream.max_transcript_chars == 40000
    assert cfg.dream.max_steps == 16
    assert DreamConfig().max_steps == 16
    assert cfg.dream.model is None
    assert cfg.dream.base_url is None


def test_valid_memory_toml_with_channel_overrides(tmp_path: Path) -> None:
    path = tmp_path / "memory.toml"
    path.write_text(
        """
enabled = true

[storage]
dir = "Custom/Memory/"

[live_tools]
default_read_global = true
default_write_global = false
default_write_channel = true

[dream]
model = "qwen3.8-pi"
base_url = "http://127.0.0.1:8000/v1"
reasoning = "medium"
interval_hours = 0

[channels.papers]
write_global = true
dream_focus = "  Research themes and methods  "
""",
        encoding="utf-8",
    )
    cfg = load_memory_config(path)
    assert isinstance(cfg, MemoryConfig)
    assert cfg.storage.dir == "Custom/Memory"
    assert cfg.dream.model == "qwen3.8-pi"
    assert cfg.dream.base_url == "http://127.0.0.1:8000/v1"
    assert cfg.dream.reasoning == "medium"
    assert cfg.dream.interval_hours == 0.0
    assert cfg.dream.max_steps == 16
    assert cfg.policy_for("papers") == ChannelMemoryPolicy(
        read_global=True,
        write_global=True,
        write_channel=True,
        dream_enabled=True,
        dream_focus="Research themes and methods",
    )
    assert cfg.policy_for("general") == ChannelMemoryPolicy(
        read_global=True,
        write_global=False,
        write_channel=True,
        dream_enabled=True,
        dream_focus="",
    )


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("enabled = 'yes'\n", "enabled"),
        ("storage = 'bad'\n", "storage"),
        ("[storage]\ndir = '../escape'\n", "storage.dir"),
        ("[storage]\ndir = '/abs/path'\n", "storage.dir"),
        ("[storage]\ndir = ''\n", "storage.dir"),
        ("[injection]\nmax_global_lines = 0\n", "max_global_lines"),
        ("[injection]\nmax_global_chars = true\n", "max_global_chars"),
        ("[dream]\ninterval_hours = -1\n", "interval_hours"),
        ("[dream]\ninterval_hours = true\n", "interval_hours"),
        ("[dream]\ninterval_hours = nan\n", "interval_hours"),
        ("[dream]\nactive_hours = 'invalid'\n", "active_hours"),
        ("[dream]\nactive_hours = '25:00-05:00'\n", "active_hours"),
        ("[dream]\nmax_steps = 51\n", "max_steps"),
        ("[dream]\nreasoning = 'extreme'\n", "reasoning"),
        ("[dream]\nbase_url = ''\n", "base_url"),
        ("[channels.papers]\ndream_focus = 123\n", "dream_focus"),
    ],
)
def test_invalid_memory_toml_raises_value_error(tmp_path: Path, content: str, match: str) -> None:
    path = tmp_path / "memory.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        load_memory_config(path)
