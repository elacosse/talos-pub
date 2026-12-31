from pathlib import Path
from typing import Any

import pytest

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, VaultConfig, load_channels
from talos.vault import VaultSandbox


def test_channel_backend_override_is_loaded_and_rejects_invalid_values(tmp_path: Path) -> None:
    channel = tmp_path / "Agents/Channels/gtd"
    channel.mkdir(parents=True)
    config = channel / "channel.yaml"
    config.write_text('title: GTD\nagent_backend: pi\nagent_model: "local"\n')
    parsed = load_channels(VaultConfig(path=tmp_path))["gtd"]
    assert parsed.agent_backend == "pi" and parsed.agent_model == "local"
    config.write_text("agent_backend: nope\n")
    with pytest.raises(ValueError, match="agent_backend"):
        load_channels(VaultConfig(path=tmp_path))


def test_paper_analysis_model_and_prompt_loading(tmp_path: Path) -> None:
    channel = tmp_path / "Agents/Channels/papers"
    channel.mkdir(parents=True)
    config = channel / "channel.yaml"
    (channel / "PAPER_ANALYSIS.md").write_text("Analyze only the paper.\n")
    config.write_text('paper_analysis_model: " gpt-4o "\n')
    loaded = load_channels(VaultConfig(path=tmp_path))["papers"]
    assert loaded.paper_analysis_model == "gpt-4o"
    assert loaded.paper_analysis_prompt == "Analyze only the paper.\n"
    config.write_text('paper_analysis_model: "   "\n')
    with pytest.raises(ValueError, match="paper_analysis_model"):
        load_channels(VaultConfig(path=tmp_path))


def test_only_selected_channel_uses_override_for_turns_and_heartbeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AgentRunner(AgentConfig(backend="openai", model="gpt-default"), ConversationStore(tmp_path / "db"))
    seen: list[tuple[str, str, str]] = []

    def pi_run(self: AgentRunner, sandbox: VaultSandbox, *args: Any, **kwargs: Any) -> str:
        seen.append((sandbox.channel.name, self.agent_cfg.backend, self.agent_cfg.model))
        return "ok"

    def openai(self: AgentRunner, sandbox: VaultSandbox, *args: Any, **kwargs: Any) -> str:
        seen.append((sandbox.channel.name, self.agent_cfg.backend, self.agent_cfg.model))
        return "ok"

    monkeypatch.setattr(AgentRunner, "_run_pi", pi_run)
    monkeypatch.setattr(AgentRunner, "_run_openai", openai)
    selected = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="gtd", title="GTD", agent_backend="pi", agent_model="local")
    )
    other = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="other", title="Other"))
    assert runner.run_turn(selected, "hello") == "ok"
    assert runner.run_heartbeat(selected, "check") == "ok"
    assert runner.run_turn(other, "hello") == "ok"
    assert seen == [("gtd", "pi", "local"), ("gtd", "pi", "local"), ("other", "openai", "gpt-default")]
    assert runner.agent_cfg.backend == "openai" and runner.agent_cfg.model == "gpt-default"


def test_channel_model_requires_valid_backend_and_preserves_default_model(tmp_path: Path) -> None:
    channel = tmp_path / "Agents/Channels/gtd"
    channel.mkdir(parents=True)
    config = channel / "channel.yaml"
    for text in ("agent_model: 123\nagent_backend: openai\n", 'agent_model: "x"\n'):
        config.write_text(text)
        with pytest.raises(ValueError, match="agent_model"):
            load_channels(VaultConfig(path=tmp_path))
    cfg = AgentConfig(backend="openai", model="gpt-default")
    runner = AgentRunner(cfg, ConversationStore(tmp_path / "db"))
    overridden = runner._for_channel(
        VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="gtd", title="GTD", agent_backend="pi"))
    )
    assert overridden.agent_cfg.backend == "pi" and overridden.agent_cfg.model == "gpt-default"
    assert (
        overridden._for_channel(
            VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="gtd", title="GTD", agent_backend="pi"))
        )
        is overridden
    )


def test_invalid_backend_rejected(tmp_path: Path) -> None:
    from talos.config import load_config

    config = tmp_path / "config.toml"
    for backend in ("agy", "agy-docker", "goose"):
        config.write_text(f'[agent]\nbackend = "{backend}"\n')
        with pytest.raises(ValueError, match="agent.backend is invalid"):
            load_config(config)
        with pytest.raises(ValueError, match="Unsupported agent backend"):
            AgentRunner(AgentConfig(backend=backend), ConversationStore(tmp_path / "db"))


def test_reasoning_options_for_agent_and_paper_analysis(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from talos.config import load_config

    config = tmp_path / "config.toml"
    config.write_text('[agent]\nbackend = "pi"\nmodel = "qwen"\nreasoning = "medium"\n')
    assert load_config(config).agent.reasoning == "medium"

    for bad_cfg in ("[agent]\nreasoning = 123\n", '[agent]\nreasoning = "invalid"\n'):
        config.write_text(bad_cfg)
        with pytest.raises(ValueError, match="agent.reasoning"):
            load_config(config)

    channel = tmp_path / "Agents/Channels/papers"
    channel.mkdir(parents=True)
    (channel / "channel.yaml").write_text(
        'agent_backend: "openai"\nagent_reasoning: "low"\npaper_analysis_model: "gpt-6.1-terra"\npaper_analysis_reasoning: "high"\n'
    )
    loaded = load_channels(VaultConfig(path=tmp_path))["papers"]
    assert loaded.agent_reasoning == "low"
    assert loaded.paper_analysis_reasoning == "high"

    (channel / "channel.yaml").write_text('paper_analysis_reasoning: "bogus"\n')
    with pytest.raises(ValueError, match="paper_analysis_reasoning"):
        load_channels(VaultConfig(path=tmp_path))

    resp_client = MagicMock()
    resp_client.responses.create.return_value = SimpleNamespace(status="completed", output=[], output_text="ok")
    resp_runner = AgentRunner(
        AgentConfig(backend="openai", model="gpt-6.1-terra", reasoning="off"),
        ConversationStore(tmp_path / "db2"),
        openai_client=resp_client,
    )
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    assert resp_runner.run_turn(sandbox, "hi") == "ok"
    assert resp_client.responses.create.call_args.kwargs["reasoning"] == {"effort": "none"}

    overridden = resp_runner._for_channel(
        VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="gtd", title="GTD", agent_reasoning="high"))
    )
    assert overridden.agent_cfg.reasoning == "high"
