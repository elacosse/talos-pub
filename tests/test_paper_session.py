import json
from pathlib import Path

from talos.config import ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.papers.session import PaperSession
from talos.vault import VaultSandbox


def test_failed_text_and_malformed_page_batches(tmp_path: Path, monkeypatch) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    session = PaperSession(sandbox, ConversationStore(tmp_path / "db"))
    assert session.execute("paper_text", {"rel_path": "missing.pdf"})[1]
    monkeypatch.setattr("talos.papers.session.inspect_pages", lambda *_: ([], False))
    assert session.execute("view_paper_pages", {"rel_path": "p.pdf", "pages": [1]})[1]

    def block(path):
        return {
            "type": "text",
            "text": "pdf\n" + json.dumps({"path": path, "sha256": "hash", "total_pages": 2, "page": {"page": 1}}),
        }

    monkeypatch.setattr("talos.papers.session.inspect_pages", lambda *_: ([block("one"), {}, block("two"), {}], False))
    assert session.execute("view_paper_pages", {"rel_path": "p.pdf", "pages": [1, 2]})[1]
