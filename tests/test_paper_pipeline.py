from __future__ import annotations

import http.client
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.papers.jobs import PaperJobs
from talos.papers.metadata import (
    PaperInput,
    _resolve_arxiv_metadata,
    _resolve_crossref_metadata,
    _resolve_html_metadata,
    _resolve_metadata,
    detect_paper_input,
)
from talos.papers.pipeline import (
    _classify_error,
    acquire_paper_job,
    analyze_paper,
)
from talos.papers.publish import (
    _citation_stem,
    _merge_managed_note,
    _vault_note_path,
    publish_paper_review,
)
from talos.vault import VaultSandbox


def test_detect_paper_input_variants() -> None:
    pdf = detect_paper_input("PDF attachment: DataLake/Papers/abc.pdf\nReview this")
    assert pdf is not None and pdf.pdf_path == "DataLake/Papers/abc.pdf"
    assert detect_paper_input("DataLake/Papers/..secret.pdf") is None

    arxiv = detect_paper_input("Read https://arxiv.org/html/2501.01234v2")
    assert arxiv is not None and arxiv.arxiv_id == "2501.01234v2"

    arxiv_doi = detect_paper_input("Check 10.48550/arXiv.2501.01234")
    assert arxiv_doi is not None and arxiv_doi.arxiv_id == "2501.01234"

    doi = detect_paper_input("Check doi:10.1038/s41586-024-00001-0.")
    assert doi is not None and doi.doi == "10.1038/s41586-024-00001-0"

    pub_doi = detect_paper_input("https://www.science.org/doi/10.1126/science.ady8732")
    assert pub_doi is not None and pub_doi.doi == "10.1126/science.ady8732"

    # Non-DOI URL with 10.xxxx in path and no paper intent is ignored
    assert detect_paper_input("Check https://github.com/org/10.1000/12345") is None

    url = detect_paper_input("Summarize https://example.com/paper)")
    assert url is not None and url.url == "https://example.com/paper"

    known_host = detect_paper_input("https://openreview.net/forum?id=123")
    assert known_host is not None and known_host.url == "https://openreview.net/forum?id=123"

    pdf_url = detect_paper_input("https://example.com/files/preprint.pdf")
    assert pdf_url is not None and pdf_url.url == "https://example.com/files/preprint.pdf"

    assert detect_paper_input("What papers did we read last week?") is None


def test_metadata_resolvers_and_error_classification() -> None:
    atom_xml = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        b"<title>Test\n Paper</title><summary>Abstract text.</summary>"
        b"<published>2026-01-15T00:00:00Z</published>"
        b"<author><name>Ada Lovelace</name></author></entry></feed>"
    )
    with patch("talos.papers.metadata.safe_get", return_value=("", "application/atom+xml", atom_xml)):
        meta = _resolve_arxiv_metadata("2501.01234")
    assert meta["title"] == "Test Paper" and meta["authors"] == ["Ada Lovelace"] and meta["date"] == "2026-01-15"

    with patch(
        "talos.papers.metadata.safe_get",
        return_value=("", "application/atom+xml", b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'),
    ):
        assert _resolve_arxiv_metadata("2501.01234") == {}

    crossref_json = json.dumps(
        {
            "message": {
                "title": ["Crossref Title"],
                "author": [{"given": "Grace", "family": "Hopper"}],
                "abstract": "<jats:p>Clean abstract.</jats:p>",
                "published-print": {"date-parts": [[2025, 3, 9]]},
                "URL": "https://doi.org/10.1/x",
            }
        }
    ).encode()
    with patch("talos.papers.metadata.safe_get", return_value=("", "application/json", crossref_json)):
        cmeta = _resolve_crossref_metadata("10.1/x")
    assert (
        cmeta["title"] == "Crossref Title" and cmeta["date"] == "2025-03-09" and cmeta["abstract"] == "Clean abstract."
    )

    html = (
        b'<html><head><meta name="description" content="ignored">'
        b'<meta name="citation_title" content="">'
        b'<meta name="citation_title" content="HTML\nTitle">'
        b'<meta name="citation_author" content="Alan Turing">'
        b'<meta name="citation_doi" content="10.1/y">'
        b'<meta name="citation_date" content="2024-05-01">'
        b'<meta name="citation_date" content="2024-06-01"></head></html>'
    )
    with patch("talos.papers.metadata.safe_get", return_value=("https://ex.com/p", "text/html", html)):
        hmeta = _resolve_html_metadata("https://ex.com/p")
    assert hmeta["title"] == "HTML Title" and hmeta["authors"] == ["Alan Turing"] and hmeta["doi"] == "10.1/y"

    with patch("talos.papers.metadata.safe_get", return_value=("https://ex.com/p", "application/pdf", b"%PDF")):
        assert _resolve_html_metadata("https://ex.com/p") == {}
    with patch("talos.papers.metadata.safe_get", return_value=("https://ex.com/p", "text/html", b"<html></html>")):
        assert _resolve_html_metadata("https://ex.com/p") == {}

    with patch("talos.papers.metadata._resolve_arxiv_metadata", return_value={"title": "A"}):
        assert _resolve_metadata(PaperInput("arxiv:1", "u", arxiv_id="1")) == {"title": "A"}
    with patch("talos.papers.metadata._resolve_crossref_metadata", return_value={"title": "D"}):
        assert _resolve_metadata(PaperInput("doi:1", "u", doi="1")) == {"title": "D"}
    with patch("talos.papers.metadata._resolve_html_metadata", side_effect=http.client.IncompleteRead(b"partial")):
        assert _resolve_metadata(PaperInput("url:1", "u", url="u")) == {}
    assert _resolve_metadata(PaperInput("p", "p")) == {}

    assert _classify_error(PermissionError("denied")) == "access_denied"
    assert _classify_error(ValueError("HTTP 429")) == "rate_limited"
    assert _classify_error(TimeoutError("timed out")) == "timeout"
    assert _classify_error(ValueError("did not return a PDF")) == "non_pdf"
    assert _classify_error(ValueError("PDF exceeds 49 MiB limit")) == "too_large"
    assert _classify_error(RuntimeError("boom")) == "fetch_failed"


def test_acquire_paper_job_edge_cases(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    store = ConversationStore(tmp_path / "db")

    # Missing/unreadable attached PDF returns clean message instead of raising
    _, _, err_reply = acquire_paper_job(
        sandbox,
        store,
        PaperInput(
            "DataLake/Papers/missing.pdf", "DataLake/Papers/missing.pdf", pdf_path="DataLake/Papers/missing.pdf"
        ),
    )
    assert err_reply is not None and "could not be read" in err_reply

    # Ambiguous Zotero match stops without creating duplicate, and PDF does not hijack zotero_error job
    zclient = MagicMock()
    zclient.api_key = "k"
    zclient.add_paper.return_value = {"status": "ambiguous", "matches": [{"key": "A"}, {"key": "B"}]}
    paper = detect_paper_input("https://arxiv.org/abs/2501.00001")
    assert paper is not None
    with patch("talos.papers.pipeline._resolve_metadata", return_value={"title": "Dup"}):
        _, job, blocked = acquire_paper_job(sandbox, store, paper, zotero_client=zclient)
    assert blocked is not None and "Multiple matching Zotero items" in blocked
    assert job["stage"] == "blocked"

    (tmp_path / "DataLake" / "Papers").mkdir(parents=True, exist_ok=True)
    (tmp_path / "DataLake" / "Papers" / "separate.pdf").write_bytes(b"%PDF-1.4\nsep")
    _, sep_job, _ = acquire_paper_job(
        sandbox,
        store,
        PaperInput(
            "DataLake/Papers/separate.pdf",
            "DataLake/Papers/separate.pdf",
            pdf_path="DataLake/Papers/separate.pdf",
        ),
    )
    assert sep_job["id"] != job["id"]

    # Existing PDF in Zotero succeeds, and re-submitting reuses confirmed pdf_source
    pdf_rel = "DataLake/Papers/zot.pdf"
    (tmp_path / pdf_rel).write_bytes(b"%PDF-1.4\nhello")
    zclient.add_paper.return_value = {"status": "exists", "key": "Z1", "title": "Existing"}
    paper2 = detect_paper_input("https://arxiv.org/abs/2501.00002")
    assert paper2 is not None
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={"title": "Existing"}),
        patch("talos.papers.pipeline.find_zotero_pdf", return_value=pdf_rel),
    ):
        _, job2, blocked2 = acquire_paper_job(sandbox, store, paper2, zotero_client=zclient)
    assert blocked2 is None and job2["stage"] == "review"
    assert job2["receipts"]["pdf_source"]["path"] == pdf_rel

    # Re-submitting same paper reuses cached pdf_source without re-fetching
    _, job2_again, blocked2_again = acquire_paper_job(sandbox, store, paper2, zotero_client=zclient)
    assert blocked2_again is None and job2_again["id"] == job2["id"]

    # Re-submitting a completed paper keeps stage="complete"
    jobs = PaperJobs(store.db_path)
    jobs.update("papers:0", job2["id"], stage="complete", metadata=job2["metadata"])
    _, job2_done, blocked2_done = acquire_paper_job(sandbox, store, paper2, zotero_client=zclient)
    assert blocked2_done is None and job2_done["stage"] == "complete"

    # If cached PDF digest changed on disk, falls through to acquire_pdf and succeeds
    (tmp_path / pdf_rel).write_bytes(b"%PDF-1.4\nchanged")
    zclient.add_paper.side_effect = httpx.HTTPError("zotero down")
    with patch("talos.papers.pipeline.acquire_pdf", return_value=pdf_rel):
        _, job2_refetched, blocked2_refetched = acquire_paper_job(sandbox, store, paper2, zotero_client=zclient)
    assert blocked2_refetched is None and job2_refetched["stage"] == "review"

    # A missing cached PDF falls back to fetching; report a blocked job if fetching fails.
    (tmp_path / pdf_rel).unlink()
    with (
        patch("talos.papers.pipeline.find_zotero_pdf", side_effect=FileNotFoundError),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=PermissionError("403")),
    ):
        _, gone_job, blocked_gone = acquire_paper_job(sandbox, store, paper2, zotero_client=zclient)
    assert gone_job["stage"] == "blocked"
    assert blocked_gone is not None and "access_denied" in blocked_gone

    paper2b = detect_paper_input("https://arxiv.org/abs/2501.00022")
    assert paper2b is not None
    zclient_err = MagicMock()
    zclient_err.api_key = "k"
    zclient_err.add_paper.side_effect = httpx.HTTPError("zotero down")
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={"title": "ErrZ"}),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=PermissionError("403")),
    ):
        _, _, blocked_err = acquire_paper_job(sandbox, store, paper2b, zotero_client=zclient_err)
    assert blocked_err is not None and "access_denied" in blocked_err

    paper2c = detect_paper_input("https://arxiv.org/abs/2501.00024")
    assert paper2c is not None
    zclient_empty = MagicMock()
    zclient_empty.api_key = "k"
    zclient_empty.add_paper.return_value = {"status": "created", "key": ""}
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={"title": "EmptyKey"}),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=PermissionError("403")),
    ):
        _, _, blocked_net = acquire_paper_job(sandbox, store, paper2c, zotero_client=zclient_empty)
    assert blocked_net is not None and "access_denied" in blocked_net

    # Empty title skips Zotero add_paper
    paper_notitle = detect_paper_input("https://arxiv.org/abs/2501.00023")
    assert paper_notitle is not None
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={}),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=PermissionError("403")),
    ):
        _, _, blocked_nt = acquire_paper_job(sandbox, store, paper_notitle, zotero_client=zclient_empty)
    assert blocked_nt is not None and "access_denied" in blocked_nt

    # Zotero item created + find_zotero_pdf missing + acquire_pdf fails -> reports Zotero item key
    zclient2 = MagicMock()
    zclient2.api_key = "k"
    zclient2.add_paper.return_value = {"status": "created", "key": "ZNEW", "title": "Blocked With Zotero"}
    paper3 = detect_paper_input("https://arxiv.org/abs/2501.00003")
    assert paper3 is not None
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={"title": "Blocked With Zotero"}),
        patch("talos.papers.pipeline.find_zotero_pdf", side_effect=FileNotFoundError("no pdf")),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=ValueError("HTTP 429")),
    ):
        _, _, blocked_z = acquire_paper_job(sandbox, store, paper3, zotero_client=zclient2)
    assert blocked_z is not None and "ZNEW" in blocked_z and "rate_limited" in blocked_z

    # Multiple blocked jobs -> attaching PDF does NOT hijack either blocked job
    pdf_new = tmp_path / "DataLake" / "Papers" / "fresh.pdf"
    pdf_new.write_bytes(b"%PDF-1.4\nfresh")
    job_fresh_id, job_fresh, _ = acquire_paper_job(
        sandbox,
        store,
        PaperInput("DataLake/Papers/fresh.pdf", "DataLake/Papers/fresh.pdf", pdf_path="DataLake/Papers/fresh.pdf"),
    )
    assert job_fresh["identity"].startswith("sha256:") and job_fresh_id

    # Empty title skips Zotero add_paper; no Zotero group ID works cleanly
    no_z_sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="plain", title="Plain"))
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value={}),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=TimeoutError("slow")),
    ):
        _, _, blocked_plain = acquire_paper_job(no_z_sandbox, store, PaperInput("url:u", "u", url="u"))
    assert blocked_plain is not None and "timeout" in blocked_plain


def test_publish_paper_review_idempotency_and_failure_isolation(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="papers", title="Papers", zotero_group_id="1", exclude_folders=["Papers"]),
    )
    store = ConversationStore(tmp_path / "db")
    jobs = PaperJobs(store.db_path)
    scope = f"papers:{store.get_epoch('papers')}"
    job_id = jobs.create(scope, "doi:10.1/ok", "https://doi.org/10.1/ok")
    jobs.update(scope, job_id, stage="review", metadata={"title": "My Great Paper"})
    jobs.receipt(scope, job_id, "zotero_item", {"key": "ZK1", "title": "My Great Paper", "status": "created"})

    zclient = MagicMock()
    zclient.api_key = "k"
    zclient.save_note.return_value = {"status": "created", "item_key": "ZK1", "note_key": "NK1"}

    msg = publish_paper_review(sandbox, store, job_id, "First review.", zotero_client=zclient)
    assert "Zotero note (created)" in msg
    notes = list((tmp_path / "DataLake" / "Papers").glob("my-great-paper-*.md"))
    assert len(notes) == 1
    note_file = notes[0]

    # Human edits outside managed markers are preserved; zotero_note receipt skips duplicate save_note
    note_file.write_text("Rating: 5/5\n\n" + note_file.read_text(), encoding="utf-8")
    msg2 = publish_paper_review(sandbox, store, job_id, "Updated review.", zotero_client=zclient)
    assert "already saved" in msg2 and zclient.save_note.call_count == 1
    updated_text = note_file.read_text(encoding="utf-8")
    assert "Rating: 5/5" in updated_text and "Updated review." in updated_text and "First review." not in updated_text

    # Zotero save_note failure still writes vault note and keeps stage != complete
    job2_id = jobs.create(scope, "doi:10.1/zfail", "https://doi.org/10.1/zfail")
    jobs.update(scope, job2_id, stage="review", metadata={"title": "ZFail"})
    jobs.receipt(scope, job2_id, "zotero_item", {"key": "ZK2", "title": "ZFail", "status": "created"})
    zclient.save_note.side_effect = httpx.HTTPError("timeout")
    msg_fail = publish_paper_review(sandbox, store, job2_id, "Review body.", zotero_client=zclient)
    assert "Zotero note save failed" in msg_fail and "vault note" in msg_fail
    job2_state = jobs.get(scope, job2_id)
    assert job2_state is not None and job2_state["stage"] == "publish"

    # _merge_managed_note variants & _vault_note_path PermissionError
    assert "Human" in _merge_managed_note("Human\n", "Title", "Body")
    dangling = _merge_managed_note("Top\n<!-- talos:review:start -->\nStale", "Title", "Fresh")
    assert "Fresh" in dangling and "Stale" not in dangling

    locked_sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="locked", title="Locked", exclude_folders=["Papers", "DataLake/Papers"]),
    )
    with pytest.raises(PermissionError):
        _vault_note_path(locked_sandbox, "slug")

    with pytest.raises(ValueError, match="not found"):
        publish_paper_review(sandbox, store, "missing-job", "Body")


def test_frontier_analyze_paper_and_citation_publishing(tmp_path: Path) -> None:
    from types import SimpleNamespace

    (tmp_path / "Papers" / "Others").mkdir(parents=True)
    (tmp_path / "DataLake" / "Papers").mkdir(parents=True)
    store = ConversationStore(tmp_path / "db")

    # Channel without paper_analysis_model skips frontier call
    plain_sb = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    assert analyze_paper(plain_sb, store, "any") == (None, None)

    frontier_sb = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(
            name="papers",
            title="Papers",
            zotero_group_id="1234567",
            paper_analysis_model="gpt-6.1-terra",
            paper_analysis_reasoning="high",
            paper_analysis_prompt="Analyze paper.",
        ),
    )
    with pytest.raises(ValueError, match="not found"):
        analyze_paper(frontier_sb, store, "missing-job")

    # Webpage metadata + body extraction (>400 chars, ignoring script/style) -> web_source analysis
    long_body = "Scientific article body text. " * 20
    html_doc = (
        f"<html><head><meta name='citation_title' content='Web Paper'>"
        f"<script>ignore me</script><style>body{{}}</style></head>"
        f"<body><p>{long_body}</p></body></html>"
    ).encode()
    with patch("talos.papers.metadata.safe_get", return_value=("https://ex.com/w", "text/html", html_doc)):
        wmeta = _resolve_html_metadata("https://ex.com/w")
    assert "web_text" in wmeta and "ignore me" not in wmeta["web_text"]

    web_paper = PaperInput("url:https://ex.com/w", "https://ex.com/w", url="https://ex.com/w")
    with (
        patch("talos.papers.pipeline._resolve_metadata", return_value=dict(wmeta)),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=ValueError("no pdf")),
    ):
        web_job_id, web_job, web_blocked = acquire_paper_job(frontier_sb, store, web_paper)
    assert web_blocked is None and "web_source" in web_job["receipts"]
    # Second call reuses existing web_source receipt
    web_job_id2, _, web_blocked2 = acquire_paper_job(frontier_sb, store, web_paper)
    assert web_blocked2 is None and web_job_id2 == web_job_id

    mock_client = MagicMock()
    mock_client.responses.create.return_value = SimpleNamespace(
        status="completed", output_text="Tags: cognitive-science, evolution\n\n# Academic Reading Notes\nWeb analysis."
    )
    web_md, web_err = analyze_paper(frontier_sb, store, web_job_id, client=mock_client)
    assert web_err is None and web_md is not None and "Web analysis." in web_md
    assert mock_client.responses.create.call_args.kwargs["reasoning"] == {"effort": "high"}
    # Cached receipt avoids second API call
    web_md_cached, _ = analyze_paper(frontier_sb, store, web_job_id, client=mock_client)
    assert web_md_cached == web_md and mock_client.responses.create.call_count == 1

    # PDF source analysis + error handling + no-source error
    jobs = PaperJobs(store.db_path)
    scope = f"papers:{store.get_epoch('papers')}"
    empty_job_id = jobs.create(scope, "url:empty", "https://ex.com/empty")
    assert analyze_paper(frontier_sb, store, empty_job_id, client=mock_client)[0] is None

    pdf_rel = "DataLake/Papers/raw_hash.pdf"
    (tmp_path / pdf_rel).write_bytes(b"%PDF-1.4\npdfcontent")
    pdf_job_id = jobs.create(scope, "arxiv:2202.04044", "https://arxiv.org/abs/2202.04044")
    jobs.update(scope, pdf_job_id, stage="review", metadata={"url": "https://arxiv.org/abs/2202.04044"})
    jobs.receipt(scope, pdf_job_id, "pdf_source", {"status": "confirmed", "path": pdf_rel, "sha256": "h"})
    jobs.receipt(scope, pdf_job_id, "zotero_item", {"key": "98F8WVA6", "title": "Aging", "status": "created"})

    # Incomplete frontier response records analysis_error
    mock_client.responses.create.return_value = SimpleNamespace(status="incomplete", output_text="")
    err_md, err_msg = analyze_paper(frontier_sb, store, pdf_job_id, client=mock_client)
    assert err_md is None and err_msg is not None and "failed" in err_msg

    # Successful PDF frontier response with YAML frontmatter + citation publishing
    frontier_output = (
        "---\n"
        'title: "Aging and the Narrowing: Innovation"\n'
        "authors:\n"
        "  - Haochuan Cui\n"
        "  - Yiling Lin\n"
        "  - James A. Evans\n"
        "date: 2022-02-08\n"
        'abstract: "Abstract."\n'
        'url: "https://arxiv.org/abs/2202.04044"\n'
        'doi: "10.48550/arXiv.2202.04044"\n'
        'arxiv: "https://arxiv.org/abs/2202.04044"\n'
        'github: "https://github.com/example/aging"\n'
        'openreview: ""\n'
        "tags:\n"
        "  - Science of Science\n"
        "  - Aging\n"
        '  - ""\n'
        "  - aging\n"
        "---\n\n"
        "Tags: extra-tag, , aging\n\n"
        "# Academic Reading Notes\nPDF analysis."
    )
    mock_client.responses.create.return_value = SimpleNamespace(status="completed", output_text=frontier_output)
    frontier_no_reasoning_sb = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(
            name="papers",
            title="Papers",
            zotero_group_id="1234567",
            paper_analysis_model="gpt-6.1-terra",
            paper_analysis_prompt="Analyze paper.",
        ),
    )
    pdf_md, pdf_err = analyze_paper(frontier_no_reasoning_sb, store, pdf_job_id, client=mock_client)
    assert pdf_err is None and pdf_md is not None
    assert "reasoning" not in mock_client.responses.create.call_args.kwargs

    zclient = MagicMock()
    zclient.api_key = "k"
    zclient.save_note.return_value = {"status": "created", "item_key": "98F8WVA6", "note_key": "NK9"}
    pub_msg = publish_paper_review(frontier_sb, store, pdf_job_id, pdf_md, zotero_client=zclient)
    assert "Papers/Others/Cui et al. - 2022 - Aging and the Narrowing - Innovation.md" in pub_msg
    zclient.save_note.assert_called_once_with(
        "98F8WVA6",
        "# Academic Reading Notes\nPDF analysis.",
        tags=["science-of-science", "aging", "extra-tag"],
    )
    saved_note = (tmp_path / "Papers/Others/Cui et al. - 2022 - Aging and the Narrowing - Innovation.md").read_text()
    assert 'zotero_key: "98F8WVA6"' in saved_note and "https://github.com/example/aging" in saved_note
    assert (tmp_path / "DataLake/Papers/Cui et al. - 2022 - Aging and the Narrowing - Innovation.pdf").exists()
    # Second publish with already-moved PDF, pre-existing authors, and non-dict/invalid YAML frontmatter is idempotent
    publish_paper_review(
        frontier_sb, store, pdf_job_id, "```markdown\n---\ntitle: T\ntags: a, b\n---\nBody\n```", zotero_client=zclient
    )
    publish_paper_review(frontier_sb, store, pdf_job_id, "---\n: bad: yaml: [\n---\nBody", zotero_client=zclient)
    publish_paper_review(frontier_sb, store, pdf_job_id, "---\n- list\n---\nBody", zotero_client=zclient)

    # Bare PDF job reconciles Zotero item during publish_paper_review when metadata is backfilled
    bare_job_id = jobs.create(scope, "sha256:bare", "DataLake/Papers/bare.pdf")
    zclient.add_paper.return_value = {"status": "ambiguous", "matches": []}
    publish_paper_review(frontier_sb, store, bare_job_id, "---\ntitle: Bare PDF\n---\nBody", zotero_client=zclient)
    zclient.add_paper.return_value = {"status": "created", "key": "ZBARE1", "title": "Bare PDF"}
    publish_paper_review(
        frontier_sb,
        store,
        bare_job_id,
        "---\ntitle: Bare PDF\nauthors: [Ada Lovelace]\ndate: 2025-01-01\nabstract: Short.\n---\nBody",
        zotero_client=zclient,
    )
    zclient.add_paper.side_effect = httpx.HTTPError("zotero down")
    bare_job2 = jobs.create(scope, "sha256:bare2", "DataLake/Papers/bare2.pdf")
    res_zerr = publish_paper_review(
        frontier_sb, store, bare_job2, "---\ntitle: Bare2\n---\nBody", zotero_client=zclient
    )
    assert "Zotero item save failed" in res_zerr

    with store._connect() as conn:
        logged = conn.execute("SELECT purpose, status, response_text FROM model_calls ORDER BY id").fetchall()
    assert len(logged) == 3 and logged[-1]["status"] == "completed" and "PDF analysis." in logged[-1]["response_text"]

    # _citation_stem 1 and 2 authors + missing fields
    assert _citation_stem({"title": "T", "authors": ["Ada Lovelace"], "date": "2024"}) == "Lovelace - 2024 - T"
    assert (
        _citation_stem({"title": "T", "authors": ["Ada Lovelace", "Alan Turing"], "date": "2024"})
        == "Lovelace and Turing - 2024 - T"
    )
    assert _citation_stem({"title": "", "authors": ["Ada"], "date": "2024"}) is None


def test_prepare_paper_turn_frontier_prompt_guides_read_before_edit(tmp_path: Path) -> None:
    from talos.papers.pipeline import prepare_paper_turn

    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="papers", title="Papers", zotero_group_id="1", paper_analysis_model="gemini-4-neon"),
    )
    store = ConversationStore(tmp_path / "db")
    note = tmp_path / "Papers/Others/Test.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Test\n", encoding="utf-8")
    fake_job = {
        "id": "job1",
        "metadata": {"title": "Test"},
        "receipts": {"vault_note": {"path": "Papers/Others/Test.md"}, "zotero_item": {"key": "ZK1"}},
    }
    with (
        patch("talos.papers.pipeline.acquire_paper_job", return_value=("job1", fake_job, None)),
        patch("talos.papers.pipeline.analyze_paper", return_value=("# Notes", None)),
    ):
        ctx = prepare_paper_turn(sandbox, store, "https://arxiv.org/abs/2612.13552")
    assert "read `Papers/Others/Test.md` before editing" in ctx.prompt_suffix
    assert "both `## Connections` and `## Why It Matters` may already be populated" in ctx.prompt_suffix
