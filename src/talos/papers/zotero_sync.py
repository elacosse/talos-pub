import html
import json
import logging
import os
import re
import tempfile
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yaml

from ..vault import _validate_public_url

START = "<!-- talos:zotero:start -->"
END = "<!-- talos:zotero:end -->"
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
logger = logging.getLogger(__name__)


class ZoteroBackoff(Exception):
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        super().__init__(f"Zotero requested a {seconds:g}-second backoff")


def check_backoff(response: httpx.Response) -> None:
    value = response.headers.get("Backoff")
    if response.status_code in (429, 503):
        value = response.headers.get("Retry-After", value or "60")
    if value:
        try:
            seconds = float(value)
        except ValueError:
            seconds = 60
        if seconds > 0:
            raise ZoteroBackoff(seconds)


def download_attachment(
    vault: Path, group_id: str, key: str, version: int, filename: str, api_key: str, client: httpx.Client
) -> str:
    if not group_id.isdecimal() or not re.fullmatch(r"[A-Z0-9]{8}", key) or version < 0:
        raise ValueError("Invalid Zotero attachment identity")
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(filename.replace("\\", "/")).name).strip(".") or "attachment"
    folder = vault / "DataLake" / "Papers" / "Zotero"
    if not folder.resolve().is_relative_to(vault.resolve()):
        raise PermissionError("Attachment directory escapes vault")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{key}-{version}-{safe_name}"
    if not target.resolve().is_relative_to(vault.resolve()) or target.is_symlink():
        raise PermissionError("Attachment path escapes vault")
    if target.exists():
        return target.relative_to(vault).as_posix()
    api_url = f"https://api.zotero.org/groups/{group_id}/items/{key}/file"
    request = client.build_request("GET", api_url, headers={"Zotero-API-Key": api_key, "Zotero-API-Version": "3"})
    response = client.send(request, stream=True, follow_redirects=False)
    try:
        check_backoff(response)
    except ZoteroBackoff:
        response.close()
        raise
    if response.is_redirect:
        location = response.headers["location"]
        response.close()
        if urlparse(location).scheme != "https":
            raise ValueError("Zotero attachment redirect must use HTTPS")
        _validate_public_url(location)
        request = client.build_request("GET", location)
        request.headers.pop("Zotero-API-Key", None)
        response = client.send(request, stream=True, follow_redirects=False)
    with closing(response):
        response.raise_for_status()
        out = tempfile.NamedTemporaryFile(dir=folder, delete=False)
        tmp = Path(out.name)
        try:
            with out:
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_ATTACHMENT_BYTES:
                        raise ValueError("Zotero attachment exceeds 100 MiB")
                    out.write(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, target)
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)
    return target.relative_to(vault).as_posix()


def fetch_incremental_items(
    client: httpx.Client,
    group_id: str,
    api_key: str,
    previous_version: int | None,
    cached: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], int, bool]:
    """Get a consistent incremental snapshot without advancing stored state."""
    if not group_id.isdecimal():
        raise ValueError("Invalid Zotero group ID")
    url = f"https://api.zotero.org/groups/{group_id}/items"
    headers = {"Zotero-API-Key": api_key, "Zotero-API-Version": "3"}
    if previous_version is not None:
        headers["If-Modified-Since-Version"] = str(previous_version)
    items = dict(cached)
    offset = 0
    current: int | None = None
    while True:
        response = client.get(
            url,
            headers=headers,
            params={"since": previous_version or 0, "includeTrashed": 1, "limit": 100, "start": offset},
        )
        check_backoff(response)
        if response.status_code == 304 and previous_version is not None:
            return items, previous_version, False
        response.raise_for_status()
        received = int(response.headers["Last-Modified-Version"])
        if current is not None and received != current:
            raise RuntimeError("Zotero library changed during pagination; retry sync")
        current = received
        page = response.json()
        for item in page:
            key = str(item["key"])
            if item.get("data", {}).get("deleted"):
                items.pop(key, None)
            else:
                items[key] = item
        offset += len(page)
        if offset >= int(response.headers["Total-Results"]):
            break
        if not page:
            raise RuntimeError("Zotero returned an incomplete page")
    if previous_version is not None:
        deleted = client.get(
            f"https://api.zotero.org/groups/{group_id}/deleted",
            headers={"Zotero-API-Key": api_key, "Zotero-API-Version": "3"},
            params={"since": previous_version},
        )
        check_backoff(deleted)
        deleted.raise_for_status()
        if int(deleted.headers["Last-Modified-Version"]) != current:
            raise RuntimeError("Zotero library changed during sync; retry")
        for key in deleted.json().get("items", []):
            items.pop(str(key), None)
    assert current is not None
    return items, current, True


def update_managed_section(path: Path, content: str) -> None:
    """Replace only the explicitly delimited Zotero section in a paper note."""
    original = path.read_text(encoding="utf-8")
    if START in content or END in content:
        raise ValueError("Zotero content contains a reserved section marker")
    start_count, end_count = original.count(START), original.count(END)
    if (start_count, end_count) == (0, 0):
        result = original + ("\n" if original.endswith("\n") else "\n\n") + START + "\n" + content + "\n" + END + "\n"
    elif (start_count, end_count) == (1, 1) and original.index(START) < original.index(END):
        prefix, rest = original.split(START, 1)
        _, suffix = rest.split(END, 1)
        result = prefix + START + "\n" + content + "\n" + END + suffix
    else:
        raise ValueError(f"Invalid Zotero section markers in {path}")
    if result != original:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            out.write(result)
        try:
            if path.read_text(encoding="utf-8") != original:
                raise RuntimeError("Paper changed during Zotero sync; retry later")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def sync_library(vault: Path, group_id: str, api_key: str, items: list[dict[str, Any]], client: httpx.Client) -> int:
    """Sync Zotero data into paper notes, preserving user-authored content."""
    papers = vault / "Papers"
    if not papers.resolve().is_relative_to(vault.resolve()):
        raise PermissionError("Paper directory escapes vault")
    papers.mkdir(parents=True, exist_ok=True)
    index: dict[str, Path] = {}
    duplicates: set[str] = set()
    failures = 0
    for path in papers.rglob("*.md"):
        if not path.resolve().is_relative_to(vault.resolve()) or path.is_symlink():
            continue
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---" not in text[4:]:
            continue
        try:
            frontmatter = yaml.safe_load(text[4:].split("\n---", 1)[0])
        except yaml.YAMLError:
            continue
        key = str(frontmatter.get("zotero_key", "")) if isinstance(frontmatter, dict) else ""
        if key in index:
            duplicates.add(key)
        elif key:
            index[key] = path

    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        data = item.get("data", {})
        if data.get("parentItem"):
            children[str(data["parentItem"])].append(item)

    for item in items:
        data = item.get("data", {})
        key = str(item.get("key", ""))
        if data.get("itemType") in ("attachment", "note", "annotation") or data.get("parentItem"):
            continue
        if not re.fullmatch(r"[A-Z0-9]{8}", key) or key in duplicates:
            logger.warning("Skipping Zotero item with invalid or duplicate key: %s", key)
            failures += 1
            continue
        path = index.get(key)
        if path is None:
            path = papers / "Zotero" / f"{key}.md"
            if not path.resolve().is_relative_to(vault.resolve()):
                raise PermissionError("Zotero note path escapes vault")
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                logger.warning("Skipping occupied Zotero note path: %s", path)
                failures += 1
                continue
            with path.open("x", encoding="utf-8") as out:
                out.write(f'---\nzotero_key: "{key}"\ncategories: [papers]\n---\n')
        metadata = {k: v for k, v in data.items() if k not in {"key", "version"}}
        rendered = [
            "## Zotero",
            "",
            "```json",
            json.dumps(metadata, ensure_ascii=False, indent=2).replace("`", "\\u0060").replace("<", "\\u003c"),
            "```",
        ]
        for child in children.get(key, []):
            child_data = child.get("data", {})
            if child_data.get("itemType") == "note":
                note = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", str(child_data.get("note", "")))
                note = html.unescape(re.sub(r"<[^>]+>", " ", note))
                rendered.extend(["", "### Zotero note", "", html.escape(note)])
            elif child_data.get("itemType") == "attachment":
                url = str(child_data.get("url", ""))
                rendered.extend(["", "### Zotero attachment", "", f"Zotero item: {child.get('key', '')}"])
                if url:
                    rendered.append(f"URL: {html.escape(url)}")
                tags = child_data.get("tags", [])
                link_only = isinstance(tags, list) and any(
                    isinstance(tag, dict) and tag.get("tag") == "talos:link-only" for tag in tags
                )
                if link_only and child_data.get("linkMode") == "imported_url":
                    parsed = urlparse(url)
                    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                        failures += 1
                        rendered.append("Link-only attachment has no valid HTTPS source URL.")
                    else:
                        rendered.append("Link-only: the Zotero-hosted file is not required; use the source URL.")
                    continue
                if child_data.get("linkMode") in ("imported_file", "imported_url"):
                    try:
                        rel = download_attachment(
                            vault,
                            group_id,
                            str(child.get("key", "")),
                            int(child.get("version", 0)),
                            str(child_data.get("filename", "attachment")),
                            api_key,
                            client,
                        )
                        rendered.append(f"Local file: [[{rel}]]")
                    except (ValueError, PermissionError, httpx.HTTPError, OSError) as exc:
                        failures += 1
                        logger.warning(
                            "Could not download Zotero attachment %s (%s)", child.get("key", ""), type(exc).__name__
                        )
                        rendered.append(
                            f"Stored attachment: https://www.zotero.org/groups/{group_id}/items/{child.get('key', '')}"
                        )
        update_managed_section(path, "\n".join(rendered))
    return failures
