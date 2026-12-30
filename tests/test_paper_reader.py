from pathlib import Path
from unittest.mock import patch

import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.papers.reader import extract_pdf_pages, read_model_pdf
from talos.vault import VaultSandbox


def sandbox(tmp_path: Path) -> VaultSandbox:
    return VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1"))


def test_pdf_text_extraction_rejects_excessive_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from talos.bounded_process import run_bounded

    def extract_with_python(command, **kwargs):
        return run_bounded([sys.executable, "-c", "print('x' * 4096)"], **kwargs)

    monkeypatch.setattr("talos.papers.reader.run_bounded", extract_with_python)
    monkeypatch.setattr("talos.papers.reader.MAX_EXTRACTED_BYTES", 1024, raising=False)
    with pytest.raises(ValueError, match="exceeds"):
        extract_pdf_pages(tmp_path / "paper.pdf")


def test_actual_pdf_extraction(tmp_path: Path) -> None:
    import shutil

    if not shutil.which("pdftotext"):
        pytest.skip("Poppler not installed")
    stream = b"BT /F1 12 Tf 40 100 Td (Entire first page) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data = b"%PDF-1.4\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    data += b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    data += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    (tmp_path / "actual.pdf").write_bytes(data)
    pages = extract_pdf_pages(tmp_path / "actual.pdf")
    assert len(pages) == 1
    assert "Entire first page" in pages[0]


def test_finds_existing_zotero_attachment(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from talos.papers.zotero import find_zotero_pdf

    sb = sandbox(tmp_path)
    client = MagicMock()
    response = client._client_ctx.return_value.__enter__.return_value.get.return_value
    response.json.return_value = [
        {"key": "ATTACH01", "version": 4, "data": {"itemType": "attachment", "contentType": "application/pdf"}}
    ]
    target = tmp_path / "DataLake/Papers/Zotero/ATTACH01-4-paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-1.4\n")
    assert find_zotero_pdf(sb, client, "PAPER001") == "DataLake/Papers/Zotero/ATTACH01-4-paper.pdf"


@pytest.mark.parametrize("link_mode", ["imported_file", "imported_url"])
def test_fetches_unsynced_zotero_pdf(tmp_path: Path, link_mode: str) -> None:
    from unittest.mock import MagicMock

    from talos.papers.zotero import find_zotero_pdf

    client = MagicMock()
    http = client._client_ctx.return_value.__enter__.return_value
    children = MagicMock()
    children.json.return_value = [
        {
            "key": "ATTACH01",
            "version": 4,
            "data": {"itemType": "attachment", "contentType": "application/pdf", "linkMode": link_mode},
        }
    ]
    redirect = MagicMock(status_code=302, headers={"location": "https://cdn.example.org/file"})
    http.get.side_effect = [children, redirect]
    with patch(
        "talos.papers.zotero.safe_get",
        return_value=("https://cdn.example.org/file", "application/pdf", b"%PDF-1.4\npaper"),
    ):
        path = find_zotero_pdf(sandbox(tmp_path), client, "PAPER001")
    assert (tmp_path / path).read_bytes() == b"%PDF-1.4\npaper"
    assert http.get.call_args.kwargs["follow_redirects"] is False


def test_read_model_pdf_and_extract_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import talos.papers.reader as reader

    sb = sandbox(tmp_path)
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"not pdf")
    with pytest.raises(ValueError, match="not a PDF"):
        read_model_pdf(sb, "paper.pdf")
    path.write_bytes(b"%PDF-12345")
    monkeypatch.setattr(reader, "MAX_MODEL_PDF_BYTES", 6)
    with pytest.raises(ValueError, match="limit"):
        read_model_pdf(sb, "paper.pdf")
    monkeypatch.setattr(reader, "MAX_MODEL_PDF_BYTES", 100)
    assert read_model_pdf(sb, "paper.pdf") == b"%PDF-12345"
    with patch("talos.papers.reader.run_bounded") as run:
        run.return_value = b""
        with pytest.raises(ValueError, match="no readable pages"):
            extract_pdf_pages(tmp_path / "paper.pdf")
        run.return_value = b"a page"
        assert extract_pdf_pages(tmp_path / "paper.pdf") == ["a page"]


def test_zotero_pdf_invalid_and_unavailable(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from talos.papers.zotero import find_zotero_pdf

    sb = sandbox(tmp_path)
    client = MagicMock()
    with pytest.raises(ValueError, match="identity"):
        find_zotero_pdf(sb, client, "../secret")
    http = client._client_ctx.return_value.__enter__.return_value
    response = http.get.return_value
    attachment_data = {"itemType": "attachment", "contentType": "application/pdf"}
    response.json.return_value = [
        {"key": "NOTE0001", "version": 1, "data": {"itemType": "note"}},
        {"key": "bad", "version": 1, "data": {"itemType": "attachment", "contentType": "application/pdf"}},
        {"key": "ATTACH01", "version": 1, "data": attachment_data},
    ]
    with pytest.raises(FileNotFoundError):
        find_zotero_pdf(sb, client, "PAPER001")
    attachment_data["linkMode"] = "imported_file"
    http.get.side_effect = [response, MagicMock(status_code=404)]
    with pytest.raises(ValueError, match="HTTP 404"):
        find_zotero_pdf(sb, client, "PAPER001")
    http.get.side_effect = None
    attachment_data.update({"linkMode": "linked_url", "url": "https://example.org/p.pdf"})
    with patch("talos.papers.zotero.acquire_pdf", return_value="paper.pdf"):
        assert find_zotero_pdf(sb, client, "PAPER001") == "paper.pdf"


def test_paper_agent_tools_check_permission_and_route(tmp_path: Path) -> None:
    import json
    from unittest.mock import MagicMock

    from talos.agent import ConversationStore, execute_tool

    store = ConversationStore(tmp_path / "db")
    restricted = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="other", title="Other"))
    assert "not enabled" in execute_tool(restricted, store, "download_paper_pdf", {"url": "https://example.org"})
    sb = sandbox(tmp_path)
    with (
        patch("talos.tool_executor.acquire_pdf", return_value="a.pdf"),
        patch("talos.tool_executor.find_zotero_pdf", return_value="b.pdf"),
    ):
        assert (
            json.loads(execute_tool(sb, store, "download_paper_pdf", {"url": "https://example.org"}))["path"] == "a.pdf"
        )
        assert (
            json.loads(execute_tool(sb, store, "find_zotero_pdf", {"item_key": "PAPER001"}, zotero_client=MagicMock()))[
                "path"
            ]
            == "b.pdf"
        )


def test_zotero_attachment_lookup_paginates_and_skips_directories(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from talos.papers.zotero import find_zotero_pdf

    client = MagicMock()
    http = client._client_ctx.return_value.__enter__.return_value
    first = MagicMock()
    first.json.return_value = [{"data": {"itemType": "note"}}] * 100
    second = MagicMock()
    second.json.return_value = [
        {"key": "ATTACH01", "version": 4, "data": {"itemType": "attachment", "contentType": "application/pdf"}}
    ]
    http.get.side_effect = [first, second]
    folder = tmp_path / "DataLake/Papers/Zotero"
    folder.mkdir(parents=True)
    (folder / "ATTACH01-4-directory").mkdir()
    (folder / "ATTACH01-4-paper.pdf").write_bytes(b"%PDF-")
    assert find_zotero_pdf(sandbox(tmp_path), client, "PAPER001").endswith("ATTACH01-4-paper.pdf")
    assert http.get.call_args.kwargs["params"]["start"] == 100


def test_link_only_zotero_pdf_is_downloaded_from_source_without_zotero_storage(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from talos.papers.zotero import find_zotero_pdf

    client = MagicMock()
    http = client._client_ctx.return_value.__enter__.return_value
    http.get.return_value.json.return_value = [
        {
            "key": "ATTACH01",
            "version": 1,
            "data": {
                "itemType": "attachment",
                "contentType": "application/pdf",
                "linkMode": "imported_url",
                "url": "https://example.org/paper.pdf",
                "tags": [{"tag": "talos:link-only"}],
            },
        }
    ]
    sb = sandbox(tmp_path)
    with patch("talos.papers.zotero.acquire_pdf", return_value="DataLake/Papers/paper.pdf") as download:
        assert find_zotero_pdf(sb, client, "PAPER001") == "DataLake/Papers/paper.pdf"
    download.assert_called_once_with(sb, "https://example.org/paper.pdf")
    assert http.get.call_count == 1
