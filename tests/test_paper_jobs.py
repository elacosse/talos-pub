from pathlib import Path

import pytest

from talos.papers.jobs import PaperJobs


def test_job_survives_restart_and_is_scoped_without_pdf(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    jobs = PaperJobs(path)
    job = jobs.create("papers", "doi:10.1234/example", "https://example.org/article")
    jobs.update("papers", job, stage="source", metadata={"title": "Paper", "source": "crossref"})
    jobs.receipt("papers", job, "zotero", {"status": "confirmed", "key": "ABCD1234"})
    result = PaperJobs(path).get("papers", job)
    assert result is not None
    assert result["stage"] == "source"
    assert result["metadata"] == {"title": "Paper", "source": "crossref"}
    assert result["receipts"]["zotero"]["key"] == "ABCD1234"
    assert PaperJobs(path).get("other", job) is None
    assert jobs.create("papers", "doi:10.1234/example", "https://example.org/article") == job
    assert jobs.create("other", "doi:10.1234/example", "https://example.org/article") != job


def test_invalid_or_unscoped_job_updates_fail(tmp_path: Path) -> None:
    jobs = PaperJobs(tmp_path / "data.db")
    job = jobs.create("papers", "doi:10.1234/example", "https://example.org")
    with pytest.raises(ValueError):
        jobs.create("", "doi:10.1234/example", "https://example.org")
    with pytest.raises(ValueError):
        jobs.update("other", job, stage="review", metadata={})
    with pytest.raises(ValueError):
        jobs.update("papers", job, stage="arbitrary", metadata={})
    with pytest.raises(ValueError):
        jobs.receipt("papers", job, "", {"status": "ok"})
    with pytest.raises(ValueError):
        jobs.receipt("other", job, "zotero", {"status": "ok"})
    with pytest.raises(ValueError):
        jobs.receipt("papers", job, "zotero", {"status": "x" * 20000})
