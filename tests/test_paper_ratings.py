from pathlib import Path

import pytest
import yaml

from talos.config import ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_paper_bot_cannot_change_or_create_human_ratings(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    paper = tmp_path / "paper.md"
    paper.write_text("---\ntitle: Paper\nrating: 5\n---\nOld text\n")
    with pytest.raises(PermissionError, match="rating"):
        sandbox.edit_file("paper.md", "rating: 5", "rating: 6")
    assert "rating: 5" in paper.read_text()
    sandbox.edit_file("paper.md", "Old text", "New text")
    assert "rating: 5" in paper.read_text()
    with pytest.raises(PermissionError, match="rating"):
        sandbox.write_file("new.md", "---\ntitle: New\nrating: 7\n---\nText")
    sandbox.write_file("new.md", "---\ntitle: New\nrating: null\n---\nText")
    with pytest.raises(PermissionError, match="rating"):
        sandbox.write_file("paper.md", "---\ntitle: Paper\n---\nRemoved rating")
    with pytest.raises(ValueError, match="Duplicate"):
        sandbox.write_file("paper.md", "---\nrating: 2\nrating: 5\n---\nDuplicate rating")


def test_paper_rating_protection_rejects_invalid_headers_and_overwriting_moves(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    with pytest.raises(ValueError, match="incomplete"):
        sandbox.write_file("broken.md", "---\nrating: 1")
    with pytest.raises(ValueError, match="mapping"):
        sandbox.write_file("broken.md", "---\n- invalid\n---\nText")
    with pytest.raises(yaml.YAMLError):
        sandbox.write_file("broken.md", "---\n? [a, b]\n: value\n---\nText")
    with pytest.raises(PermissionError, match="ratings"):
        sandbox.append_file("new.md", "---\nrating: 4\n---\nText")
    (tmp_path / "source.md").write_text("---\ntitle: Source\n---\nText")
    (tmp_path / "destination.md").write_text("---\nrating: 5\n---\nHuman score")
    with pytest.raises(PermissionError, match="rating"):
        sandbox.move_file("source.md", "destination.md")
    assert (tmp_path / "source.md").exists()
    assert "rating: 5" in (tmp_path / "destination.md").read_text()
