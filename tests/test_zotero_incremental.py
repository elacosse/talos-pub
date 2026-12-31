from pathlib import Path
from typing import Any

import httpx
import pytest

from talos.agent import ConversationStore
from talos.papers.zotero_sync import fetch_incremental_items, sync_library


def test_incremental_fetch_reuses_cache_and_updates_child(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    parent = {"key": "PARENT01", "version": 1, "data": {"itemType": "journalArticle", "title": "Paper"}}
    child: dict[str, Any] = {
        "key": "CHILD001",
        "version": 1,
        "data": {"itemType": "note", "parentItem": "PARENT01", "note": "old"},
    }
    requests = []
    version = 1

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {"Last-Modified-Version": str(version)}
        if request.url.path.endswith("/deleted"):
            return httpx.Response(200, headers=headers, json={"items": []})
        if request.headers.get("If-Modified-Since-Version") == str(version):
            return httpx.Response(304, headers=headers)
        changed = (
            [parent, child] if version == 1 else [{**child, "version": 2, "data": {**child["data"], "note": "new"}}]
        )
        return httpx.Response(200, headers={**headers, "Total-Results": str(len(changed))}, json=changed)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        items, current, changed = fetch_incremental_items(client, "123", "key", *store.zotero_snapshot("123"))
        assert changed and current == 1
        sync_library(tmp_path / "vault", "123", "key", list(items.values()), client)
        store.save_zotero_snapshot("123", current, items)
        requests.clear()
        cached, current, changed = fetch_incremental_items(client, "123", "key", *store.zotero_snapshot("123"))
        assert not changed and len(requests) == 1 and len(cached) == 2
        version = 2
        updated, current, changed = fetch_incremental_items(client, "123", "key", *store.zotero_snapshot("123"))
        assert changed and current == 2
        sync_library(tmp_path / "vault", "123", "key", list(updated.values()), client)
        assert "new" in next((tmp_path / "vault/Papers").rglob("*.md")).read_text()


def test_incremental_rejects_changed_library_version(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    store.save_zotero_snapshot("123", 1, {})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deleted"):
            return httpx.Response(200, headers={"Last-Modified-Version": "3"}, json={"items": []})
        return httpx.Response(200, headers={"Last-Modified-Version": "2", "Total-Results": "0"}, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(RuntimeError, match="changed"):
        fetch_incremental_items(client, "123", "key", *store.zotero_snapshot("123"))
    assert store.zotero_snapshot("123")[0] == 1


def test_incremental_removes_deleted_and_trashed_items_from_cache(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    store.save_zotero_snapshot("123", 1, {"A": {"key": "A"}, "B": {"key": "B"}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deleted"):
            return httpx.Response(200, headers={"Last-Modified-Version": "2"}, json={"items": ["A"]})
        return httpx.Response(
            200,
            headers={"Last-Modified-Version": "2", "Total-Results": "1"},
            json=[{"key": "B", "data": {"deleted": True}}],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        items, version, changed = fetch_incremental_items(client, "123", "key", *store.zotero_snapshot("123"))
    assert items == {} and version == 2 and changed


def test_incremental_rejects_invalid_id_and_partial_page() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"Last-Modified-Version": "1", "Total-Results": "1"}, json=[])
        )
    ) as client:
        with pytest.raises(ValueError, match="group ID"):
            fetch_incremental_items(client, "bad", "key", None, {})
        with pytest.raises(RuntimeError, match="incomplete"):
            fetch_incremental_items(client, "123", "key", None, {})


def test_incremental_rejects_remote_change_between_pages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        return httpx.Response(
            200,
            headers={"Last-Modified-Version": "1" if start == 0 else "2", "Total-Results": "101"},
            json=[{"key": str(i)} for i in range(100)],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(RuntimeError, match="changed"):
        fetch_incremental_items(client, "123", "key", None, {})
