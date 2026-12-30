from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_live_prompt_edits_and_channel_override(tmp_path: Path) -> None:
    shared = tmp_path / "Agents/Prompts/operational.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text(
        yaml.safe_dump(
            {
                "step_limit": "shared",
                "tools": {
                    "read_file": {
                        "description": "custom read",
                        "parameters": {"rel_path": "custom path", "unknown": "ignored"},
                    }
                },
            }
        )
    )
    channel = tmp_path / "Agents/Channels/papers/PROMPTS.yaml"
    channel.parent.mkdir(parents=True)
    channel.write_text("step_limit: channel one\n")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    assert sandbox.operational_prompt("step_limit") == "channel one"
    with pytest.raises(PermissionError):
        sandbox.write_file("Agents/Prompts/operational.yaml", shared.read_text())
    channel.write_text("step_limit: channel two\n")
    assert sandbox.operational_prompt("step_limit") == "channel two"
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[], output_text="done")
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), client)
    runner.run_turn(sandbox, "hi")
    tools = client.responses.create.call_args.kwargs["tools"]
    read_tool = next(tool for tool in tools if tool["name"] == "read_file")
    assert read_tool["description"] == "custom read"
    assert read_tool["parameters"]["properties"]["rel_path"]["description"] == "custom path"
    channel.unlink()
    assert sandbox.operational_prompt("step_limit") == "shared"


def test_invalid_operational_config_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "Agents/Prompts/operational.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("- not a mapping\n")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    with pytest.raises(ValueError, match="mapping"):
        sandbox.operational_config()
    path.write_text("step_limit: 123\n")
    with pytest.raises(ValueError, match="must be text"):
        sandbox.operational_prompt("step_limit")


@pytest.mark.parametrize("bad_tools", ["invalid", {"read_file": "invalid"}])
def test_invalid_tool_descriptions_fail_before_model_call(tmp_path: Path, bad_tools: object) -> None:
    path = tmp_path / "Agents/Prompts/operational.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"tools": bad_tools}))
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    client = MagicMock()
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), client)
    with pytest.raises(ValueError, match="mapping"):
        runner.run_turn(sandbox, "hi")
    client.responses.create.assert_not_called()


def test_missing_step_prompt_stops_without_final_request(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    client = MagicMock()
    call = SimpleNamespace(type="function_call", name="list_files", arguments="{}", call_id="c")
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[call], output_text="")
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), client)
    assert "Check the tool logs" in runner.run_turn(sandbox, "hello", max_steps=1)
    assert client.responses.create.call_count == 1


def test_missing_heartbeat_prompt_does_not_call_model(tmp_path: Path) -> None:
    import asyncio
    from datetime import datetime

    from talos.config import Config
    from talos.service import TelegramRouter

    vault = VaultConfig(path=tmp_path)
    runner = MagicMock()
    router = TelegramRouter(Config(vault=vault), ConversationStore(tmp_path / "db"), runner)
    channel = ChannelConfig(name="test", title="Test")
    assert asyncio.run(router.run_channel_heartbeat(channel, datetime(2026, 1, 1, 12))) == []
    runner.run_heartbeat.assert_not_called()
