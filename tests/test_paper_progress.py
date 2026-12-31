from pathlib import Path

import pytest

from talos.papers.progress import PaperProgress


def test_progress_survives_restart_and_scopes_digest_and_channel(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    progress = PaperProgress(db)
    progress.record_pages("papers", "paper.pdf", "a" * 64, 3, [1, 3])
    reloaded = PaperProgress(db)
    result = reloaded.get("papers", "paper.pdf", "a" * 64)
    assert result["pages_supplied"] == [1, 3]
    assert reloaded.get("other", "paper.pdf", "a" * 64)["pages_supplied"] == []
    assert reloaded.get("papers", "paper.pdf", "b" * 64)["pages_supplied"] == []


def test_cached_extracted_text_is_scoped_by_document_digest(tmp_path: Path) -> None:
    progress = PaperProgress(tmp_path / "history.db")
    progress.save_text("papers", "paper.pdf", "a" * 64, ["first page", "second page"])
    assert progress.get_text("papers", "paper.pdf", "a" * 64) == ["first page", "second page"]
    assert progress.get_text("papers", "paper.pdf", "b" * 64) is None


def test_extracted_text_limits(tmp_path: Path) -> None:
    progress = PaperProgress(tmp_path / "history.db")
    with pytest.raises(ValueError):
        progress.save_text("papers", "paper.pdf", "digest", [])
