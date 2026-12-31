import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from talos.config import load_config
from talos.conversation_store import ConversationStore
from talos.papers.zotero_sync import (
    ZoteroBackoff,
    check_backoff,
    download_attachment,
    fetch_incremental_items,
    sync_library,
    update_managed_section,
)
from talos.service import sync_zotero_groups, zotero_poll_loop


def test_zero_backoff_allows_progress() -> None:
    check_backoff(httpx.Response(200, headers={"Backoff": "0"}))


def test_managed_section_preserves_existing_text(tmp_path: Path) -> None:
    note = tmp_path / "paper.md"
    original = "---\nzotero_key: ABCD1234\n---\n\nMy own review.\n"
    note.write_text(original)
    update_managed_section(note, "Title: First")
    first = note.read_text()
    assert first.startswith(original)
    assert "Title: First" in first
    update_managed_section(note, "Title: Second")
    second = note.read_text()
    assert second.startswith(original)
    assert "Title: First" not in second
    assert "Title: Second" in second
    update_managed_section(note, "Title: Second")
    assert note.read_text() == second


def test_malformed_managed_section_is_not_overwritten(tmp_path: Path) -> None:
    note = tmp_path / "paper.md"
    original = "My review\n<!-- talos:zotero:start -->\nMy text"
    note.write_text(original)
    with pytest.raises(ValueError):
        update_managed_section(note, "new metadata")
    assert note.read_text() == original


@pytest.mark.parametrize("marker", ["<!-- talos:zotero:start -->", "<!-- talos:zotero:end -->"])
def test_managed_section_rejects_reserved_marker(tmp_path: Path, marker: str) -> None:
    note = tmp_path / "paper.md"
    note.write_text("Review")
    with pytest.raises(ValueError, match="reserved"):
        update_managed_section(note, marker)
    assert note.read_text() == "Review"


@pytest.mark.parametrize(
    "status,headers,seconds",
    [
        (200, {"Backoff": "900"}, 900),
        (429, {"Retry-After": "60"}, 60),
        (429, {}, 60),
        (429, {"Retry-After": "invalid"}, 60),
    ],
)
def test_zotero_rate_limit_is_respected(status: int, headers: dict[str, str], seconds: int) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, headers=headers))) as client:
        with pytest.raises(ZoteroBackoff) as exc:
            fetch_incremental_items(client, "123", "secret", None, {})
    assert exc.value.seconds == seconds


def test_polling_intervals_load_from_toml(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("[granola]\npoll_interval_minutes = 2\n[zotero]\npoll_interval_minutes = 360\n")
    result = load_config(config)
    assert result.granola.poll_interval_minutes == 2
    assert result.zotero.poll_interval_minutes == 360


@pytest.mark.parametrize("section", ["granola", "zotero"])
def test_polling_intervals_allow_zero_and_reject_negative(tmp_path: Path, section: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"[{section}]\npoll_interval_minutes = 0\n")
    assert getattr(load_config(config), section).poll_interval_minutes == 0
    config.write_text(f"[{section}]\npoll_interval_minutes = -1\n")
    with pytest.raises(ValueError, match="non-negative"):
        load_config(config)


def test_sync_preserves_review_and_imports_children(tmp_path: Path) -> None:
    papers = tmp_path / "Papers"
    papers.mkdir()
    paper = papers / "Existing.md"
    paper.write_text('---\nzotero_key: "ABCD1234"\n---\nMy review.\n')
    items = [
        {"key": "ABCD1234", "version": 2, "data": {"itemType": "journalArticle", "title": "A paper"}},
        {"key": "NOTE1234", "data": {"itemType": "note", "parentItem": "ABCD1234", "note": "<p>My note</p>"}},
        {
            "key": "LINK1234",
            "data": {
                "itemType": "attachment",
                "parentItem": "ABCD1234",
                "linkMode": "linked_url",
                "url": "https://example.org/a.pdf",
            },
        },
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500))) as client:
        sync_library(tmp_path, "123", "secret", items, client)
        first = paper.read_text()
        assert first.startswith('---\nzotero_key: "ABCD1234"\n---\nMy review.\n')
        assert "A paper" in first and "My note" in first and "https://example.org/a.pdf" in first
        sync_library(tmp_path, "123", "secret", items, client)
        assert paper.read_text() == first


def test_sync_creates_missing_paper_without_overwriting(tmp_path: Path) -> None:
    items = [{"key": "ABCD1234", "version": 1, "data": {"itemType": "journalArticle", "title": "A paper"}}]
    with httpx.Client() as client:
        sync_library(tmp_path, "123", "secret", items, client)
    files = list((tmp_path / "Papers").rglob("*.md"))
    assert len(files) == 1
    assert "ABCD1234" in files[0].read_text()


def test_stored_attachment_download_does_not_send_key_to_redirect(tmp_path: Path) -> None:
    items = [
        {"key": "ABCD1234", "data": {"itemType": "journalArticle", "title": "A paper"}},
        {
            "key": "FILE1234",
            "version": 1,
            "data": {
                "itemType": "attachment",
                "parentItem": "ABCD1234",
                "linkMode": "imported_file",
                "filename": "paper.pdf",
            },
        },
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.zotero.org":
            assert request.headers["Zotero-API-Key"] == "secret"
            return httpx.Response(302, headers={"Location": "https://storage.example.org/file"})
        assert "Zotero-API-Key" not in request.headers
        return httpx.Response(200, content=b"pdf contents")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        sync_library(tmp_path, "123", "secret", items, client)
    files = list((tmp_path / "DataLake" / "Papers" / "Zotero").iterdir())
    assert len(files) == 1 and files[0].read_bytes() == b"pdf contents"


def test_zotero_poll_runs_and_can_be_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(tmp_path / "missing.toml")
    store = ConversationStore(tmp_path / "talos.db")
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    config.zotero.poll_interval_minutes = 0
    with patch("talos.service.sync_zotero_groups") as sync:
        asyncio.run(zotero_poll_loop(config, store))
        sync.assert_not_called()
    config.zotero.poll_interval_minutes = 360
    with (
        patch("talos.service.sync_zotero_groups", return_value=0) as sync,
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError) as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(zotero_poll_loop(config, store))
    sync.assert_called_once_with(config, "secret", store)
    sleep.assert_awaited_once_with(21600)


def test_zotero_poll_logs_errors_and_keeps_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(tmp_path / "missing.toml")
    store = ConversationStore(tmp_path / "talos.db")
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    with (
        patch("talos.service.sync_zotero_groups", side_effect=RuntimeError("failure")),
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(zotero_poll_loop(config, store))


def test_zotero_poll_waits_for_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(tmp_path / "missing.toml")
    store = ConversationStore(tmp_path / "talos.db")
    config.zotero.poll_interval_minutes = 1
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    with (
        patch("talos.service.sync_zotero_groups", side_effect=ZoteroBackoff(900)),
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError) as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(zotero_poll_loop(config, store))
    sleep.assert_awaited_once_with(900)


def test_zotero_sync_uses_distinct_channel_groups(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.toml")
    store = ConversationStore(tmp_path / "talos.db")
    with (
        patch(
            "talos.service.load_channels",
            return_value={
                "first": type("Channel", (), {"zotero_group_id": "123"})(),
                "second": type("Channel", (), {"zotero_group_id": "123"})(),
            },
        ),
        patch("talos.service.fetch_incremental_items", return_value=({}, 1, True)) as fetch,
        patch("talos.service.sync_library", return_value=0) as sync,
    ):
        sync_zotero_groups(config, "secret", store)
    assert fetch.call_count == sync.call_count == 1


def test_duplicate_and_invalid_notes_are_left_alone(tmp_path: Path) -> None:
    papers = tmp_path / "Papers"
    papers.mkdir()
    for name in ("a.md", "b.md"):
        (papers / name).write_text("---\nzotero_key: ABCD1234\n---\nreview")
    (papers / "plain.md").write_text("no frontmatter")
    (papers / "bad.md").write_text("---\ninvalid: [\n---\n")
    (papers / "empty.md").write_text("---\ntitle: No key\n---\n")
    (papers / "scalar.md").write_text("---\nhello\n---\n")
    (papers / "link.md").symlink_to(papers / "a.md")
    items = [
        {"key": "ABCD1234", "data": {"itemType": "journalArticle"}},
        {"key": "bad", "data": {"itemType": "journalArticle"}},
        {"key": "CHILD123", "data": {"itemType": "annotation", "parentItem": "ABCD1234"}},
    ]
    with httpx.Client() as client:
        sync_library(tmp_path, "123", "secret", items, client)
    assert (papers / "a.md").read_text().endswith("review")
    assert (papers / "b.md").read_text().endswith("review")


def test_failed_attachment_retains_reference(tmp_path: Path) -> None:
    items = [
        {"key": "ABCD1234", "data": {"itemType": "journalArticle"}},
        {"key": "FILE1234", "data": {"itemType": "attachment", "parentItem": "ABCD1234", "linkMode": "imported_file"}},
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as client:
        sync_library(tmp_path, "123", "secret", items, client)
    assert "https://www.zotero.org/groups/123/items/FILE1234" in next((tmp_path / "Papers").rglob("*.md")).read_text()


def test_attachment_security_checks_and_existing_file(tmp_path: Path) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"file"))) as client:
        with pytest.raises(ValueError):
            download_attachment(tmp_path, "bad", "FILE1234", 1, "a.pdf", "secret", client)
        rel = download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)
        assert download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client) == rel
        (tmp_path / rel).unlink()
        (tmp_path / rel).symlink_to(tmp_path / "outside")
        with pytest.raises(PermissionError):
            download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_attachment_rejects_insecure_redirect(tmp_path: Path) -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(302, headers={"Location": "http://example.com"}))
    ) as client:
        with pytest.raises(ValueError, match="HTTPS"):
            download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_attachment_respects_zotero_backoff(tmp_path: Path) -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "120"}))
    ) as client:
        with pytest.raises(ZoteroBackoff):
            download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_attachment_limit_cleans_up_and_race_does_not_overwrite(tmp_path: Path) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"too long"))) as client:
        with patch("talos.papers.zotero_sync.MAX_ATTACHMENT_BYTES", 2), pytest.raises(ValueError, match="exceeds"):
            download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)
        assert not list((tmp_path / "DataLake/Papers/Zotero").iterdir())
        with patch("talos.papers.zotero_sync.os.link", side_effect=FileExistsError):
            download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_failed_attachment_closes_temporary_file_before_unlink(tmp_path: Path) -> None:
    import tempfile

    open_files = []
    original_factory = tempfile.NamedTemporaryFile
    original_unlink = Path.unlink

    def track_file(*args: Any, **kwargs: Any) -> Any:
        file = original_factory(*args, **kwargs)
        open_files.append(file)
        return file

    def check_closed(path: Path, *args: Any, **kwargs: Any) -> None:
        assert all(file.closed for file in open_files)
        original_unlink(path, *args, **kwargs)

    with (
        httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"too long"))) as client,
        patch("talos.papers.zotero_sync.tempfile.NamedTemporaryFile", side_effect=track_file),
        patch.object(Path, "unlink", check_closed),
        patch("talos.papers.zotero_sync.MAX_ATTACHMENT_BYTES", 2),
        pytest.raises(ValueError, match="exceeds"),
    ):
        download_attachment(tmp_path, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_managed_note_concurrent_change_is_preserved(tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("original")
    with (
        patch.object(Path, "read_text", side_effect=["original", "changed"]),
        pytest.raises(RuntimeError, match="changed"),
    ):
        update_managed_section(note, "new")
    assert note.read_text() == "original"


def test_sync_rejects_symlinked_directories(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    (vault / "Papers").symlink_to(outside, target_is_directory=True)
    with httpx.Client() as client, pytest.raises(PermissionError):
        sync_library(vault, "123", "secret", [], client)
    (vault / "Papers").unlink()
    (vault / "Papers").mkdir()
    (vault / "Papers/Zotero").symlink_to(outside, target_is_directory=True)
    items = [{"key": "ABCD1234", "data": {"itemType": "journalArticle"}}]
    with httpx.Client() as client, pytest.raises(PermissionError):
        sync_library(vault, "123", "secret", items, client)
    (vault / "DataLake").symlink_to(outside, target_is_directory=True)
    with httpx.Client() as client, pytest.raises(PermissionError):
        download_attachment(vault, "123", "FILE1234", 1, "a.pdf", "secret", client)


def test_occupied_new_note_and_unhandled_child_are_skipped(tmp_path: Path) -> None:
    folder = tmp_path / "Papers/Zotero"
    folder.mkdir(parents=True)
    (folder / "ABCD1234.md").write_text("Do not overwrite")
    items = [
        {"key": "ABCD1234", "data": {"itemType": "journalArticle"}},
        {"key": "OTHER123", "data": {"itemType": "journalArticle"}},
        {"key": "ANNO1234", "data": {"itemType": "annotation", "parentItem": "OTHER123"}},
    ]
    with httpx.Client() as client:
        sync_library(tmp_path, "123", "secret", items, client)
    assert (folder / "ABCD1234.md").read_text() == "Do not overwrite"


def test_link_only_tag_preserves_source_without_downloading_missing_attachment(tmp_path: Path) -> None:
    items = [
        {"key": "PAPER001", "version": 1, "data": {"itemType": "journalArticle", "title": "Example"}},
        {
            "key": "ATTACH01",
            "version": 1,
            "data": {
                "itemType": "attachment",
                "parentItem": "PAPER001",
                "linkMode": "imported_url",
                "url": "https://example.org/paper.pdf",
                "filename": "paper.pdf",
                "tags": [{"tag": "talos:link-only"}],
            },
        },
    ]
    with httpx.Client() as client, patch("talos.papers.zotero_sync.download_attachment") as download:
        assert sync_library(tmp_path, "123", "secret", items, client) == 0
    download.assert_not_called()
    note = next((tmp_path / "Papers").rglob("*.md")).read_text()
    assert "https://example.org/paper.pdf" in note
    assert "Link-only" in note


@pytest.mark.parametrize("url", ["", "http://example.org/paper", "https://user@example.org/paper"])
def test_link_only_requires_an_https_source_url(tmp_path: Path, url: str) -> None:
    items = [
        {"key": "PAPER001", "version": 1, "data": {"itemType": "journalArticle", "title": "Example"}},
        {
            "key": "ATTACH01",
            "version": 1,
            "data": {
                "itemType": "attachment",
                "parentItem": "PAPER001",
                "linkMode": "imported_url",
                "url": url,
                "tags": [{"tag": "talos:link-only"}],
            },
        },
    ]
    with httpx.Client() as client, patch("talos.papers.zotero_sync.download_attachment") as download:
        assert sync_library(tmp_path, "123", "secret", items, client) == 1
    download.assert_not_called()
    note = next((tmp_path / "Papers").rglob("*.md")).read_text()
    assert "no valid HTTPS source URL" in note
