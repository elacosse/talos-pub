from pathlib import Path

import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_hidden_files_do_not_crowd_out_notes_and_remain_protected(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    hidden = tmp_path / ".obsidian"
    hidden.mkdir()
    for index in range(130):
        (hidden / f"{index:03}.json").write_text("{}")
    (tmp_path / "note.md").write_text("visible")
    assert "note.md" in sandbox.build_file_tree()
    with pytest.raises(PermissionError):
        sandbox.read_file(".obsidian/000.json")
    with pytest.raises(PermissionError):
        sandbox.list_files(subpath=".obsidian")
