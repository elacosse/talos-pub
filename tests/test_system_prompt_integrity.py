from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, VaultConfig, load_channels
from talos.vault import VaultSandbox


def test_configured_system_prompt_reaches_model_unmodified(tmp_path: Path) -> None:
    vault = VaultConfig(path=tmp_path)
    channel_dir = tmp_path / vault.channels_dir / "papers"
    channel_dir.mkdir(parents=True)
    (channel_dir / "channel.yaml").write_text("title: Papers\nzotero_group_id: '1'\n")
    original = "  Human-maintained instructions.\n\n"
    (channel_dir / "SYSTEM.md").write_text(original)
    sandbox = VaultSandbox(vault, load_channels(vault)["papers"])
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output=[], output_text="Done")
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "db"), client)
    assert runner.run_turn(sandbox, "Hello") == "Done"
    messages = client.responses.create.call_args.kwargs["input"]
    assert [message for message in messages if message["role"] == "system"] == [{"role": "system", "content": original}]
    assert "Zotero Group Library ID: 1" in messages[1]["content"]
    assert "When reviewing a paper" not in str(messages)
