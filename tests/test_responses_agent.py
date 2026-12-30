from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_terra_tool_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "hello.md").write_text("hello")
    store = ConversationStore(tmp_path / "db.sqlite")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    call = SimpleNamespace(type="function_call", name="read_file", arguments='{"rel_path":"hello.md"}', call_id="c1")
    client = MagicMock()
    client.responses.create.side_effect = [
        SimpleNamespace(output=[call], output_text=""),
        SimpleNamespace(output=[], output_text="Found hello."),
    ]
    runner = AgentRunner(AgentConfig(model="any-model"), store, openai_client=client)
    assert runner.run_turn(sandbox, "Read hello") == "Found hello."
    sent = client.responses.create.call_args_list[1].kwargs
    assert {"type": "function_call_output", "call_id": "c1", "output": "hello"} in sent["input"]
    assert any(t["name"] == "read_file" for t in sent["tools"])


def test_terra_handles_invalid_arguments_and_step_limit(
    tmp_path: Path, operational_prompts: Callable[[Path, str], None]
) -> None:
    operational_prompts(tmp_path, "Agents/Channels")
    store = ConversationStore(tmp_path / "db.sqlite")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    call = SimpleNamespace(type="function_call", name="read_file", arguments="{invalid", call_id="c1")
    client = MagicMock()
    client.responses.create.side_effect = [
        SimpleNamespace(output=[call], output_text=""),
        SimpleNamespace(output=[], output_text="The read failed; nothing was changed."),
    ]
    runner = AgentRunner(AgentConfig(model="any-model"), store, openai_client=client)
    assert "The read failed" in runner.run_turn(sandbox, "Read", max_steps=1)
    assert any(t["name"] == "zotero_search" for t in client.responses.create.call_args_list[0].kwargs["tools"])


def test_terra_rejects_incomplete_response(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db.sqlite")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(status="incomplete", output=[], output_text="")
    runner = AgentRunner(AgentConfig(model="any-model"), store, openai_client=client)
    with pytest.raises(RuntimeError, match="incomplete"):
        runner.run_turn(sandbox, "Hello")
