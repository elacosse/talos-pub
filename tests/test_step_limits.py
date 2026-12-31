from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, VaultConfig, load_channels
from talos.vault import VaultSandbox


def test_step_limit_gets_final_response_without_tools(
    tmp_path: Path, operational_prompts: Callable[[Path, str], None]
) -> None:
    operational_prompts(tmp_path, "Agents/Channels")
    (tmp_path / "note.md").write_text("contents")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", max_tool_steps=1))
    client = MagicMock()
    call = SimpleNamespace(type="function_call", name="read_file", arguments='{"rel_path":"note.md"}', call_id="1")
    client.responses.create.side_effect = [
        SimpleNamespace(status="completed", output=[call], output_text=""),
        SimpleNamespace(status="completed", output=[], output_text="Read the note; other work remains."),
    ]
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), openai_client=client)
    result = runner.run_turn(sandbox, "Review")
    assert "Read the note" in result
    assert "limit" in result.lower()
    assert not client.responses.create.call_args.kwargs.get("tools")


def test_channel_limit_validation(tmp_path: Path) -> None:
    directory = tmp_path / "Agents/Channels/papers"
    directory.mkdir(parents=True)
    path = directory / "channel.yaml"
    path.write_text("title: Papers\nmax_tool_steps: 20\n")
    assert load_channels(VaultConfig(path=tmp_path))["papers"].max_tool_steps == 20
    path.write_text("max_tool_steps: 0\n")
    with pytest.raises(ValueError, match="max_tool_steps"):
        load_channels(VaultConfig(path=tmp_path))


def test_paper_channel_has_larger_default_tool_budget(tmp_path: Path) -> None:
    root = tmp_path / "Agents/Channels"
    for name, content in [("papers", 'zotero_group_id: "123"\n'), ("general", "title: General\n")]:
        (root / name).mkdir(parents=True)
        (root / name / "channel.yaml").write_text(content)
    channels = load_channels(VaultConfig(path=tmp_path))
    assert channels["papers"].max_tool_steps == 40
    assert channels["general"].max_tool_steps == 8
    (root / "papers/channel.yaml").write_text('zotero_group_id: "123"\nmax_tool_steps: 12\n')
    assert load_channels(VaultConfig(path=tmp_path))["papers"].max_tool_steps == 12


def test_channel_pi_model_limits_are_loaded_and_validated(tmp_path: Path) -> None:
    directory = tmp_path / "Agents/Channels/papers"
    directory.mkdir(parents=True)
    config = directory / "channel.yaml"
    config.write_text(
        "agent_backend: pi\nagent_model: local\npi_context_window: 64000\npi_max_output_tokens: 12000\npi_timeout_seconds: 1200\n"
    )
    channel = load_channels(VaultConfig(path=tmp_path))["papers"]
    assert (channel.pi_context_window, channel.pi_max_output_tokens, channel.pi_timeout_seconds) == (64000, 12000, 1200)
    for bad in (
        "pi_max_output_tokens: true",
        "pi_context_window: 0",
        "pi_timeout_seconds: -1",
        "pi_context_window: 100\npi_max_output_tokens: 100",
    ):
        config.write_text(bad + "\n")
        with pytest.raises(ValueError):
            load_channels(VaultConfig(path=tmp_path))


def test_step_limit_final_call_failure_reports_uncertainty(
    tmp_path: Path, operational_prompts: Callable[[Path, str], None]
) -> None:
    operational_prompts(tmp_path, "Agents/Channels")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    client = MagicMock()
    call = SimpleNamespace(type="function_call", name="list_files", arguments="{}", call_id="1")
    client.responses.create.side_effect = [SimpleNamespace(output=[call], output_text=""), OSError("offline")]
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), openai_client=client)
    assert "Check the tool logs" in runner.run_turn(sandbox, "Review", max_steps=1)
