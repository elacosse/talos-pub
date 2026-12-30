import base64
import json
import subprocess
from pathlib import Path

import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_pdfvision_batches_pages_in_one_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from talos.papers.pdfvision import inspect_pages

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        folder = Path(command[command.index("--render-output") + 1])
        pages = []
        for number in (1, 3):
            image = folder / f"page-{number}.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
            pages.append({"page": number, "text": f"page {number}", "image": str(image)})
        return json.dumps({"totalPages": 3, "pages": pages}).encode()

    monkeypatch.setattr("talos.papers.pdfvision.run_bounded", fake_run)
    content, failed = inspect_pages(sandbox, {"rel_path": "paper.pdf", "pages": [1, 3]})
    assert not failed and isinstance(content, list) and len(calls) == 1
    assert [block["type"] for block in content] == ["text", "image", "text", "image"]
    assert '"page": 3' in content[2]["text"]


def test_large_page_text_does_not_hide_valid_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )

    def fake_run(command, **kwargs):
        image = Path(command[command.index("--render-output") + 1]) / "page.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
        return json.dumps({"totalPages": 1, "pages": [{"page": 1, "text": "x" * 80000, "image": str(image)}]}).encode()

    monkeypatch.setattr("talos.papers.pdfvision.run_bounded", fake_run)
    content, failed = inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})
    assert not failed and isinstance(content, list) and content[1]["type"] == "image"
    assert '"text_truncated": true' in content[0]["text"]
    assert len(content[0]["text"]) < 10000


def test_pdfvision_preserves_bounded_warnings_and_rejects_nontext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    page_text = ["text"]

    def fake_run(command, **kwargs):
        image = Path(command[command.index("--render-output") + 1]) / "page.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nimage")
        return json.dumps(
            {
                "totalPages": 1,
                "pages": [{"page": 1, "text": page_text[0], "warnings": ["caution"], "image": str(image)}],
            }
        ).encode()

    monkeypatch.setattr("talos.papers.pdfvision.run_bounded", fake_run)
    content, failed = inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})
    assert not failed and isinstance(content, list) and "caution" in content[0]["text"]
    page_text[0] = None
    assert inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})[1]


def test_pdfvision_page_returns_text_and_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )

    def fake_run(command, **kwargs):
        assert "--no-cache" in command
        output = Path(command[command.index("--render-output") + 1]) / "page.png"
        output.write_bytes(b"\x89PNG\r\n\x1a\nimage")
        return json.dumps({"totalPages": 2, "pages": [{"page": 1, "text": "hello", "image": str(output)}]}).encode()

    monkeypatch.setattr("talos.papers.pdfvision.run_bounded", fake_run)
    content, failed = inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})
    assert not failed and isinstance(content, list)
    assert "hello" in content[0]["text"]
    assert base64.b64decode(content[1]["data"]).startswith(b"\x89PNG")


def test_pdfvision_enforces_vault_exclusions(tmp_path: Path) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "private").mkdir()
    (tmp_path / "private/paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path, ignore_folders=["private"]),
        ChannelConfig(name="papers", title="Papers", zotero_group_id="1"),
    )
    _, failed = inspect_page(sandbox, {"rel_path": "private/paper.pdf", "page": 1})
    assert failed


def test_pdfvision_rejects_outside_symlink_and_invalid_page(tmp_path: Path) -> None:
    from talos.papers.pdfvision import inspect_page

    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-secret")
    (vault / "link.pdf").symlink_to(outside)
    sandbox = VaultSandbox(VaultConfig(path=vault), ChannelConfig(name="papers", title="Papers", zotero_group_id="1"))
    assert inspect_page(sandbox, {"rel_path": "link.pdf", "page": 1})[1]
    assert inspect_page(sandbox, {"rel_path": "link.pdf", "page": True})[1]


def test_pdfvision_reports_missing_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    monkeypatch.setenv("PATH", "")
    content, failed = inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})
    assert failed and "could not be inspected" in content


@pytest.mark.parametrize("mode", ["too_much_text", "wrong_page", "outside_image", "invalid_image", "timeout"])
def test_pdfvision_rejects_incomplete_or_invalid_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from talos.papers.pdfvision import inspect_page

    (tmp_path / "paper.pdf").write_bytes(b"%PDF-test")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )

    def fake_run(command, **kwargs):
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 60)
        image = Path(command[command.index("--render-output") + 1]) / "page.png"
        image.write_bytes(b"invalid image")
        page = {
            "page": 2 if mode == "wrong_page" else 1,
            "text": "x" * (2_000_100 if mode == "too_much_text" else 1),
            "image": str(tmp_path / "outside.png" if mode == "outside_image" else image),
        }
        data = json.dumps({"totalPages": 2, "pages": [page]}).encode()
        if len(data) > kwargs["max_bytes"]:
            raise ValueError("Subprocess output exceeds the configured limit")
        return data

    monkeypatch.setattr("talos.papers.pdfvision.run_bounded", fake_run)
    assert inspect_page(sandbox, {"rel_path": "paper.pdf", "page": 1})[1]


def test_pdfvision_rejects_invalid_document_and_disabled_channel(tmp_path: Path) -> None:
    from talos.papers.pdfvision import inspect_page, paper_digest

    (tmp_path / "paper.pdf").write_text("not a PDF")
    papers = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1"))
    other = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="other", title="Other"))
    assert inspect_page(papers, {"rel_path": "paper.pdf", "page": 1})[1]
    assert inspect_page(other, {"rel_path": "paper.pdf", "page": 1})[1]
    with pytest.raises(ValueError):
        paper_digest(papers, "paper.pdf")
    with pytest.raises(PermissionError):
        paper_digest(other, "paper.pdf")
