from pathlib import Path

from talos.config import ChannelConfig, VaultConfig
from talos.papers.progress import PaperProgress
from talos.papers.text import read_paper_text
from talos.vault import VaultSandbox


def test_text_is_cached_and_returned_in_bounded_page_chunks(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "paper.pdf").write_bytes(b"%PDF-synthetic")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    progress = PaperProgress(tmp_path / "test.db")
    calls = []
    monkeypatch.setattr("talos.papers.text.extract_pdf_pages", lambda path: calls.append(path) or ["a" * 7000, "b"])
    result, failed = read_paper_text(sandbox, progress, {"rel_path": "paper.pdf"})
    assert not failed and isinstance(result, dict) and result["page_chars"] == [7000, 1]
    result, failed = read_paper_text(sandbox, progress, {"rel_path": "paper.pdf", "page": 1})
    assert not failed and isinstance(result, dict) and len(result["text"]) == 6000 and result["next_offset"] == 6000
    result, failed = read_paper_text(sandbox, progress, {"rel_path": "paper.pdf", "page": 1, "offset": 6000})
    assert not failed and isinstance(result, dict) and len(result["text"]) == 1000 and result["next_offset"] is None
    assert len(calls) == 1


def test_text_rejects_invalid_inputs_and_file_changes(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-synthetic")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    progress = PaperProgress(tmp_path / "test.db")
    for args in [{"rel_path": "paper.pdf", "page": 0}, {"rel_path": "paper.pdf", "offset": True}]:
        assert read_paper_text(sandbox, progress, args)[1]
    monkeypatch.setattr("talos.papers.text.extract_pdf_pages", lambda path: ["abc"])
    assert read_paper_text(sandbox, progress, {"rel_path": "paper.pdf", "page": 2})[1]
    assert read_paper_text(sandbox, progress, {"rel_path": "paper.pdf", "page": 1, "offset": 4})[1]
    pdf.write_bytes(b"%PDF-changed")

    def changed(path):
        pdf.write_bytes(b"%PDF-again")
        return ["abc"]

    monkeypatch.setattr("talos.papers.text.extract_pdf_pages", changed)
    assert read_paper_text(sandbox, progress, {"rel_path": "paper.pdf"})[1]
