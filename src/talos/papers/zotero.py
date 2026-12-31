"""Zotero REST API client and PDF attachment locator."""

from __future__ import annotations

import contextlib
import html
import os
import re
from collections.abc import Iterator
from typing import Any

import httpx

from ..vault import VaultSandbox
from .download import acquire_pdf, safe_get, save_pdf
from .metadata import PaperInput

ZOTERO_API_BASE = "https://api.zotero.org"


def _markdown_to_zotero_html(md_text: str) -> str:
    text = md_text.strip()
    if text.startswith("---\n"):
        end_idx = text.find("\n---", 4)
        if end_idx != -1:
            text = text[end_idx + 4 :].strip()
    lines_out: list[str] = []
    for raw_line in text.splitlines():
        escaped = html.escape(raw_line.strip())
        if not escaped:
            continue
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"`(.+?)`", r"<code>\1</code>", escaped)
        if escaped.startswith("### "):
            lines_out.append(f"<h3>{escaped[4:]}</h3>")
        elif escaped.startswith("## "):
            lines_out.append(f"<h2>{escaped[3:]}</h2>")
        elif escaped.startswith("# "):
            lines_out.append(f"<h1>{escaped[2:]}</h1>")
        elif escaped.startswith(("- ", "* ")):
            lines_out.append(f"<p>• {escaped[2:]}</p>")
        else:
            lines_out.append(f"<p>{escaped}</p>")
    return "\n".join(lines_out)


class ZoteroClient:
    def __init__(
        self,
        group_id: str,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.group_id = group_id.strip()
        self.api_key = api_key if api_key is not None else os.environ.get("ZOTERO_API_KEY", "")
        self._client = http_client

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ValueError("ZOTERO_API_KEY is not configured in environment.")
        return {
            "Zotero-API-Version": "3",
            "Zotero-API-Key": self.api_key,
            "Content-Type": "application/json",
        }

    @contextlib.contextmanager
    def _client_ctx(self) -> Iterator[httpx.Client]:
        if self._client is not None:
            yield self._client
        else:
            with httpx.Client(timeout=20.0) as client:
                yield client

    def _format_item(self, item: dict[str, Any]) -> dict[str, Any]:
        key = str(item.get("key", ""))
        data = item.get("data", {})
        creators = [
            f"{c.get('firstName', '')} {c.get('lastName', '')}".strip() or str(c.get("name", ""))
            for c in data.get("creators", [])
        ]
        return {
            "key": key,
            "version": int(item.get("version", data.get("version", 0))),
            "itemType": str(data.get("itemType", "")),
            "title": str(data.get("title", "")),
            "authors": [c for c in creators if c],
            "date": str(data.get("date", "")),
            "DOI": str(data.get("DOI", "")),
            "url": str(data.get("url", "")),
            "tags": [str(t.get("tag", "")) for t in data.get("tags", []) if t.get("tag")],
            "zotero_uri": f"zotero://select/groups/{self.group_id}/items/{key}",
            "zotero_web": f"https://www.zotero.org/groups/{self.group_id}/items/{key}",
        }

    def search_items(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        url = f"{ZOTERO_API_BASE}/groups/{self.group_id}/items/top"
        with self._client_ctx() as client:
            resp = client.get(
                url,
                headers=self._headers(),
                params={"q": query, "qmode": "everything", "limit": limit, "format": "json"},
            )
            resp.raise_for_status()
            items: list[dict[str, Any]] = resp.json()
        return [self._format_item(item) for item in items if item.get("data", {}).get("itemType") != "note"]

    def add_paper(
        self,
        title: str,
        authors: list[str] | None = None,
        date_str: str = "",
        url: str = "",
        doi: str = "",
        abstract: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        norm_doi = doi.strip().lower()
        norm_url = url.strip().rstrip("/").lower()
        norm_title = " ".join(title.split()).casefold()
        matches: dict[str, dict[str, Any]] = {}
        queries = dict.fromkeys(query for query in (doi.strip(), url.strip(), title.strip()) if query)
        for query in queries:
            for item in self.search_items(query, limit=100):
                if (
                    (norm_doi and item["DOI"].strip().lower() == norm_doi)
                    or (norm_url and item["url"].strip().rstrip("/").lower() == norm_url)
                    or (norm_title and " ".join(item["title"].split()).casefold() == norm_title)
                ):
                    matches[item["key"]] = item
        if len(matches) == 1:
            return {"status": "exists", **next(iter(matches.values()))}
        if matches:
            return {"status": "ambiguous", "matches": list(matches.values())}

        creators: list[dict[str, str]] = []
        for author in authors or []:
            stripped = author.strip()
            if not stripped:
                continue
            parts = stripped.rsplit(" ", 1)
            if len(parts) == 2:
                creators.append({"creatorType": "author", "firstName": parts[0], "lastName": parts[1]})
            else:
                creators.append({"creatorType": "author", "name": parts[0]})

        payload: dict[str, Any] = {
            "itemType": "journalArticle",
            "title": title.strip(),
            "creators": creators,
            "date": date_str.strip(),
            "url": url.strip(),
            "DOI": doi.strip(),
            "abstractNote": abstract.strip(),
            "tags": [{"tag": t.strip()} for t in (tags or []) if t.strip()],
        }
        api_url = f"{ZOTERO_API_BASE}/groups/{self.group_id}/items"
        with self._client_ctx() as client:
            resp = client.post(api_url, headers=self._headers(), json=[payload])
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
        created_obj = body.get("successful", {}).get("0", {})
        formatted = self._format_item(created_obj or {"key": "", "data": payload})
        return {"status": "created", **formatted}

    def save_note(
        self,
        item_key: str,
        note_markdown: str,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        html_note = _markdown_to_zotero_html(note_markdown)
        if not html_note:
            raise ValueError("Zotero review note cannot be empty")
        tag_set = {"minerva-summary", *(t.strip() for t in (tags or []) if t.strip())}
        note_tags = [{"tag": t} for t in sorted(tag_set)]
        children_url = f"{ZOTERO_API_BASE}/groups/{self.group_id}/items/{item_key}/children"
        items_url = f"{ZOTERO_API_BASE}/groups/{self.group_id}/items"

        with self._client_ctx() as client:
            children: list[dict[str, Any]] = []
            while True:
                children_resp = client.get(
                    children_url,
                    headers=self._headers(),
                    params={"format": "json", "limit": 100, "start": len(children)},
                )
                children_resp.raise_for_status()
                page: list[dict[str, Any]] = children_resp.json()
                children.extend(page)
                if len(page) < 100:
                    break

            for child in children:
                data = child.get("data", {})
                if data.get("itemType") == "note":
                    existing_tags = {str(t.get("tag", "")) for t in data.get("tags", [])}
                    if "minerva-summary" in existing_tags:
                        note_key = str(child.get("key", ""))
                        version = int(child.get("version", data.get("version", 0)))
                        original_note = str(data.get("note", ""))
                        if html_note in original_note:
                            return {"status": "unchanged", "item_key": item_key, "note_key": note_key}
                        addition = "<h2>Review update</h2>\n" + html_note
                        if original_note.lstrip().startswith("<div") and original_note.rstrip().endswith("</div>"):
                            end = original_note.rfind("</div>")
                            updated_note = original_note[:end] + "\n" + addition + "\n" + original_note[end:]
                        else:
                            updated_note = original_note + "\n" + addition
                        retained_tags = [dict(tag) for tag in data.get("tags", []) if isinstance(tag, dict)]
                        retained_tags.extend(tag for tag in note_tags if tag["tag"] not in existing_tags)
                        patch_resp = client.patch(
                            f"{items_url}/{note_key}",
                            headers=self._headers(),
                            json={"note": updated_note, "tags": retained_tags, "version": version},
                        )
                        patch_resp.raise_for_status()
                        return {"status": "updated", "item_key": item_key, "note_key": note_key}

            post_resp = client.post(
                items_url,
                headers=self._headers(),
                json=[{"itemType": "note", "parentItem": item_key, "note": html_note, "tags": note_tags}],
            )
            post_resp.raise_for_status()
            body: dict[str, Any] = post_resp.json()
            created_note = body.get("successful", {}).get("0", {})
            note_key = str(created_note.get("key", ""))
            return {"status": "created", "item_key": item_key, "note_key": note_key}


def find_zotero_pdf(sandbox: VaultSandbox, client: ZoteroClient, item_key: str) -> str:
    """Find or download a PDF child of an item in this channel's Zotero group."""
    group = sandbox.channel.zotero_group_id or ""
    if not group.isdecimal() or not re.fullmatch(r"[A-Z0-9]{8}", item_key):
        raise ValueError("Invalid Zotero item identity")
    folder = sandbox.resolve_path("DataLake/Papers/Zotero")
    children: list[dict[str, Any]] = []
    with client._client_ctx() as http:
        while True:
            response = http.get(
                f"{ZOTERO_API_BASE}/groups/{group}/items/{item_key}/children",
                headers=client._headers(),
                params={"format": "json", "limit": 100, "start": len(children)},
            )
            response.raise_for_status()
            page = response.json()
            children.extend(page)
            if len(page) < 100:
                break
    for child in children:
        data = child.get("data", {})
        key = str(child.get("key", ""))
        version = child.get("version")
        if data.get("itemType") != "attachment" or data.get("contentType") != "application/pdf":
            continue
        if not re.fullmatch(r"[A-Z0-9]{8}", key) or not isinstance(version, int) or version < 0:
            continue
        for path in folder.glob(f"{key}-{version}-*"):
            rel = path.relative_to(sandbox.root).as_posix()
            resolved = sandbox.resolve_path(rel)
            if resolved.is_file():
                return rel
        tags = data.get("tags", [])
        if data.get("linkMode") == "imported_url" and isinstance(tags, list):
            if any(isinstance(tag, dict) and tag.get("tag") == "talos:link-only" for tag in tags):
                return acquire_pdf(sandbox, str(data.get("url", "")))
        if data.get("linkMode") in ("imported_file", "imported_url"):
            with client._client_ctx() as http:
                response = http.get(
                    f"{ZOTERO_API_BASE}/groups/{group}/items/{key}/file",
                    headers=client._headers(),
                    follow_redirects=False,
                )
                if response.status_code not in (301, 302, 303, 307, 308):
                    raise ValueError(f"Zotero attachment unavailable (HTTP {response.status_code})")
                location = response.headers.get("location", "")
            _, _, contents = safe_get(location)
            return save_pdf(sandbox, contents)
        if data.get("linkMode") == "linked_url" and data.get("url"):
            return acquire_pdf(sandbox, str(data["url"]))
    raise FileNotFoundError("No synced PDF attachment is available for this Zotero item")


def _zotero_for(sandbox: VaultSandbox, zotero_client: ZoteroClient | None) -> ZoteroClient | None:
    if zotero_client is not None:
        return zotero_client
    if not sandbox.channel.zotero_group_id:
        return None
    client = ZoteroClient(group_id=sandbox.channel.zotero_group_id)
    return client if client.api_key else None


def _reconcile_zotero_item(
    client: ZoteroClient,
    metadata: dict[str, Any],
    paper: PaperInput,
) -> dict[str, Any] | None:
    title = str(metadata.get("title") or "").strip()
    if not title:
        return None
    return client.add_paper(
        title=title,
        authors=[str(a) for a in metadata.get("authors", []) if a],
        date_str=str(metadata.get("date") or ""),
        url=str(metadata.get("url") or paper.source),
        doi=str(metadata.get("doi") or paper.doi or ""),
        abstract=str(metadata.get("abstract") or ""),
    )
