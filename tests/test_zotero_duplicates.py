from unittest.mock import patch

from talos.papers.zotero import ZoteroClient


def item(key: str, title: str, doi: str = "", url: str = "") -> dict[str, str]:
    return {"key": key, "title": title, "DOI": doi, "url": url}


def test_add_paper_searches_title_even_when_doi_has_no_match() -> None:
    client = ZoteroClient("123", api_key="test")
    existing = item("OLDITEM1", "Same Paper", url="https://example.com/paper.pdf")

    def search(query: str, limit: int = 10) -> list[dict[str, str]]:
        return [existing] if query == "Same Paper" else []

    with patch.object(client, "search_items", side_effect=search), patch.object(client, "_client_ctx") as network:
        result = client.add_paper("Same Paper", doi="10.1234/new", url="https://example.com/landing")
    assert result["status"] == "exists" and result["key"] == "OLDITEM1"
    network.assert_not_called()


def test_add_paper_refuses_ambiguous_existing_matches() -> None:
    client = ZoteroClient("123", api_key="test")
    with (
        patch.object(
            client, "search_items", return_value=[item("EXIST001", "Same Paper"), item("EXIST002", "Same Paper")]
        ),
        patch.object(client, "_client_ctx") as network,
    ):
        result = client.add_paper("Same Paper", doi="10.1234/new")
    assert result["status"] == "ambiguous" and len(result["matches"]) == 2
    network.assert_not_called()


def test_save_note_preserves_existing_text_and_human_tags() -> None:
    import httpx

    old = "<p>Human annotation that must remain.</p>"
    child = {
        "key": "NOTE1234",
        "version": 4,
        "data": {
            "itemType": "note",
            "note": old,
            "tags": [{"tag": "minerva-summary"}, {"tag": "human-tag", "type": 1}],
        },
    }
    writes = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[child])
        if request.method == "PATCH":
            import json

            writes.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = ZoteroClient("123", api_key="test", http_client=http)
        result = client.save_note("PARENT01", "## New findings\nVerified review", tags=["new-tag"])
    assert result["status"] == "updated" and len(writes) == 1
    assert old in writes[0]["note"] and "New findings" in writes[0]["note"]
    assert {"tag": "human-tag", "type": 1} in writes[0]["tags"]


def test_save_note_is_idempotent_and_keeps_existing_wrapper() -> None:
    import json

    import httpx
    import pytest

    child = {
        "key": "NOTE1234",
        "version": 4,
        "data": {"itemType": "note", "note": "<div><p>Old text</p></div>", "tags": [{"tag": "minerva-summary"}]},
    }
    writes = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[child])
        if request.method == "PATCH":
            writes.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = ZoteroClient("123", api_key="test", http_client=http)
        with pytest.raises(ValueError, match="empty"):
            client.save_note("PARENT01", "")
        assert client.save_note("PARENT01", "## New")["status"] == "updated"
        assert writes[0]["note"].startswith("<div><p>Old text</p>") and writes[0]["note"].endswith("</div>")
        child["data"]["note"] = writes[0]["note"]
        assert client.save_note("PARENT01", "## New")["status"] == "unchanged"
        assert len(writes) == 1


def test_save_note_finds_existing_note_beyond_first_page() -> None:
    import httpx

    pages = []
    existing = {
        "key": "NOTE1234",
        "version": 1,
        "data": {"itemType": "note", "note": "<p>Existing review</p>", "tags": [{"tag": "minerva-summary"}]},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            start = int(request.url.params.get("start", "0"))
            pages.append(start)
            return httpx.Response(200, json=[{"data": {"itemType": "attachment"}}] * 100 if start == 0 else [existing])
        if request.method == "PATCH":
            return httpx.Response(204)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        result = ZoteroClient("123", api_key="test", http_client=http).save_note("PARENT01", "New review")
    assert result["status"] == "updated"
    assert pages == [0, 100]
