"""Vault Markdown formatting and idempotent paper review publication."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from typing import Any

import httpx
import yaml

from ..conversation_store import ConversationStore
from ..vault import VaultSandbox
from .jobs import PaperJobs
from .metadata import PaperInput, _bound_metadata, _clean_title
from .zotero import ZoteroClient, _reconcile_zotero_item, _zotero_for

_START_MARKER = "<!-- talos:review:start -->"
_END_MARKER = "<!-- talos:review:end -->"


def _citation_stem(metadata: dict[str, Any]) -> str | None:
    title = _clean_title(str(metadata.get("title") or ""))
    authors = [_clean_title(str(a)) for a in metadata.get("authors", []) if _clean_title(str(a))]
    date_str = str(metadata.get("date") or "")
    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", date_str)
    if not title or not authors or not year_match:
        return None
    surnames = [re.sub(r"[:/\\?%*|<>\".]+", "", a.split()[-1]).strip() or "Author" for a in authors]
    if len(surnames) == 1:
        author_cite = surnames[0]
    elif len(surnames) == 2:
        author_cite = f"{surnames[0]} and {surnames[1]}"
    else:
        author_cite = f"{surnames[0]} et al."
    safe_title = re.sub(r"[:/\\?%*|<>\"]+", " - ", title)
    safe_title = re.sub(r"\s+", " ", safe_title).strip(" -.")[:110]
    return f"{author_cite} - {year_match.group(1)} - {safe_title}"


def _build_frontmatter(
    metadata: dict[str, Any],
    zotero_key: str,
    group_id: str | None,
    tags: list[str],
) -> str:
    today = date.today().isoformat()
    now_stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    title = json.dumps(_clean_title(str(metadata.get("title") or "")), ensure_ascii=False)
    date_val = json.dumps(str(metadata.get("date") or today), ensure_ascii=False)
    abstract = json.dumps(_clean_title(str(metadata.get("abstract") or "")), ensure_ascii=False)
    url = json.dumps(str(metadata.get("url") or ""), ensure_ascii=False)
    raw_doi = str(metadata.get("doi") or "")
    doi_url = f"https://doi.org/{raw_doi}" if raw_doi and not raw_doi.startswith("http") else raw_doi
    doi = json.dumps(doi_url, ensure_ascii=False)
    arxiv = json.dumps(str(metadata.get("arxiv") or ""), ensure_ascii=False)
    github = json.dumps(str(metadata.get("github") or ""), ensure_ascii=False)
    openreview = json.dumps(str(metadata.get("openreview") or ""), ensure_ascii=False)
    z_uri = f"zotero://select/groups/{group_id}/items/{zotero_key}" if zotero_key and group_id else ""
    z_web = f"https://www.zotero.org/groups/{group_id}/items/{zotero_key}" if zotero_key and group_id else ""
    authors = [_clean_title(str(a)) for a in metadata.get("authors", []) if _clean_title(str(a))]
    authors_block = "\n" + "\n".join(f"  - {json.dumps(a, ensure_ascii=False)}" for a in authors)
    tags_block = "\n" + "\n".join(f"  - {json.dumps(t, ensure_ascii=False)}" for t in tags) if tags else " []"
    return (
        "---\n"
        f"title: {title}\n"
        f"authors:{authors_block}\n"
        f"date: {date_val}\n"
        f"abstract: {abstract}\n"
        f"url: {url}\n"
        f"doi: {doi}\n"
        f"arxiv: {arxiv}\n"
        f"github: {github}\n"
        f"openreview: {openreview}\n"
        f'zotero_key: "{zotero_key}"\n'
        f'zotero_uri: "{z_uri}"\n'
        f'zotero_web: "{z_web}"\n'
        f"tags:{tags_block}\n"
        f"time: {now_stamp}\n"
        f"created: {today}\n"
        f"updated: {today}\n"
        "categories:\n"
        "  - papers\n"
        "rating: null\n"
        "generated-by: AI\n"
        "---\n\n"
    )


def _normalize_tag(raw: object) -> str:
    return re.sub(r"[^a-z0-9/_-]+", "-", str(raw).strip().lower()).strip("-")


def _extract_tags(review_markdown: str, metadata: dict[str, Any]) -> tuple[str, list[str]]:
    tags: list[str] = []
    body = re.sub(r"^\s*```(?:markdown|yaml|md)?\s*\n", "", review_markdown.strip(), flags=re.IGNORECASE)
    body = re.sub(r"\n```\s*$", "", body).strip()
    if body.startswith("---\n") and "\n---" in body[4:]:
        fm_raw, rest = body[4:].split("\n---", 1)
        body = rest.lstrip("\r\n")
        try:
            parsed = yaml.safe_load(fm_raw)
        except yaml.YAMLError:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("title", "date", "abstract", "url", "doi", "arxiv", "github", "openreview"):
                val = _clean_title(str(parsed.get(key) or ""))
                if val and val.lower() not in ("null", "none", "n/a") and not metadata.get(key):
                    metadata[key] = val
            if isinstance(parsed.get("authors"), list) and not metadata.get("authors"):
                metadata["authors"] = [_clean_title(str(a)) for a in parsed["authors"] if _clean_title(str(a))]
            raw_tags = parsed.get("tags")
            tag_items = (
                raw_tags
                if isinstance(raw_tags, list)
                else re.split(r"[,;]", raw_tags)
                if isinstance(raw_tags, str)
                else []
            )
            for item in tag_items:
                if (cleaned := _normalize_tag(item)) and cleaned not in tags:
                    tags.append(cleaned)
    kept_lines: list[str] = []
    for line in body.splitlines():
        match = re.match(r"^\s*(?:\*\*Tags:\*\*|Tags:)\s*(.+)$", line, re.IGNORECASE)
        if match:
            for raw in re.split(r"[,;]", match.group(1)):
                if (cleaned := _normalize_tag(raw)) and cleaned not in tags:
                    tags.append(cleaned)
        else:
            kept_lines.append(line)
    return "\n".join(kept_lines).strip(), tags


def _slugify(text: str, identity: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-.").lower()
    short_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
    return f"{slug[:70] or 'paper-review'}-{short_hash}"


def _vault_note_path(sandbox: VaultSandbox, slug: str, citation: str | None = None) -> str:
    candidates = [f"Papers/{slug}.md", f"DataLake/Papers/{slug}.md"]
    if citation:
        candidates.insert(0, f"Papers/Others/{citation}.md")
    for rel_path in candidates:
        try:
            sandbox.resolve_path(rel_path, for_write=True)
            return rel_path
        except PermissionError:
            continue
    raise PermissionError(f"Channel '{sandbox.channel.name}' has no writable path for paper notes")


def _merge_managed_note(existing: str | None, title: str, review_markdown: str) -> str:
    clean = _clean_title(title)
    managed = f"{_START_MARKER}\n{review_markdown.strip()}\n{_END_MARKER}"
    if existing is None:
        return f"# {clean}\n\n{managed}\n"
    if _START_MARKER in existing and _END_MARKER in existing:
        before, rest = existing.split(_START_MARKER, 1)
        _, after = rest.split(_END_MARKER, 1)
        return f"{before}{managed}{after}"
    if _START_MARKER in existing:
        before, _ = existing.split(_START_MARKER, 1)
        return f"{before}{managed}\n"
    return existing.rstrip() + f"\n\n{managed}\n"


def publish_paper_review(
    sandbox: VaultSandbox,
    store: ConversationStore,
    job_id: str,
    review_markdown: str,
    zotero_client: ZoteroClient | None = None,
) -> str:
    """Idempotently publish a completed paper review to Zotero and the Obsidian vault."""
    jobs = PaperJobs(store.db_path)
    scope = f"{sandbox.channel.name}:{store.get_epoch(sandbox.channel.name)}"
    job = jobs.get(scope, job_id)
    if job is None:
        raise ValueError("Paper job not found")
    metadata = dict(job["metadata"])
    cleaned_review, tags = _extract_tags(review_markdown, metadata)
    metadata = _bound_metadata(metadata)
    jobs.update(scope, job_id, stage="publish", metadata=metadata)
    saved_to: list[str] = []
    warnings: list[str] = []
    zclient = _zotero_for(sandbox, zotero_client)
    zotero_item = job["receipts"].get("zotero_item")
    if zclient is not None and zotero_item is None and metadata.get("title") and "zotero_error" not in job["receipts"]:
        try:
            res = _reconcile_zotero_item(zclient, metadata, PaperInput(str(job["identity"]), str(job["source"])))
            if res and res.get("key"):
                zotero_item = {"key": res["key"], "title": res.get("title", metadata["title"]), "status": res["status"]}
                jobs.receipt(scope, job_id, "zotero_item", zotero_item)
        except (httpx.HTTPError, ValueError, OSError) as exc:
            warnings.append(f"Zotero item save failed ({type(exc).__name__})")
    zotero_key = str(zotero_item.get("key") or "") if isinstance(zotero_item, dict) else ""
    if zclient is not None and zotero_key:
        existing_note = job["receipts"].get("zotero_note")
        if isinstance(existing_note, dict) and existing_note.get("note_key"):
            saved_to.append("Zotero note (already saved)")
        else:
            try:
                note_res = (
                    zclient.save_note(zotero_key, cleaned_review, tags=tags)
                    if tags
                    else zclient.save_note(zotero_key, cleaned_review)
                )
                jobs.receipt(scope, job_id, "zotero_note", note_res)
                saved_to.append(f"Zotero note ({note_res['status']})")
            except (httpx.HTTPError, ValueError, OSError) as exc:
                warnings.append(f"Zotero note save failed ({type(exc).__name__})")

    title = _clean_title(str(metadata.get("title") or job["identity"]))
    citation = _citation_stem(metadata) if (sandbox.root / "Papers" / "Others").is_dir() else None
    vault_rel = job["receipts"].get("vault_note", {}).get("path") or _vault_note_path(
        sandbox, _slugify(title, job["identity"]), citation=citation
    )

    pdf_source = job["receipts"].get("pdf_source")
    if citation and isinstance(pdf_source, dict) and str(pdf_source.get("path", "")).startswith("DataLake/Papers/"):
        target_pdf = f"DataLake/Papers/{citation}.pdf"
        current_pdf = str(pdf_source["path"])
        if (
            current_pdf != target_pdf
            and (sandbox.root / current_pdf).is_file()
            and not (sandbox.root / target_pdf).exists()
        ):
            moved_pdf = sandbox.move_file(current_pdf, target_pdf)
            jobs.receipt(scope, job_id, "pdf_source", {**pdf_source, "path": moved_pdf})

    existing = None
    try:
        existing = sandbox.read_file(vault_rel)
    except FileNotFoundError:
        existing = None
    merged = _merge_managed_note(existing, title, cleaned_review)
    if existing is None and citation:
        merged = _build_frontmatter(metadata, zotero_key, sandbox.channel.zotero_group_id, tags) + merged
    sandbox.write_file(vault_rel, merged)
    jobs.receipt(scope, job_id, "vault_note", {"path": vault_rel})
    saved_to.append(f"vault note `{vault_rel}`")

    if not warnings:
        jobs.update(scope, job_id, stage="complete", metadata=metadata)
    status = "Saved " + " and ".join(saved_to) + "."
    return f"{status} {' '.join(warnings)}".strip()
