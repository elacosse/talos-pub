"""Paper input detection and external metadata resolution (arXiv, Crossref, HTML)."""

from __future__ import annotations

import http.client
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlsplit

from .download import safe_get

logger = logging.getLogger(__name__)

_PDF_ATTACHED_RE = re.compile(
    r"(?:\[PDF attached:|PDF attachment:)\s*(DataLake/Papers/[A-Za-z0-9_.-]+\.pdf)"
    r"|\b(DataLake/Papers/[A-Za-z0-9_.-]+\.pdf)\b"
)
_ARXIV_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html)/|arXiv:|10\.48550/arXiv\.)(\d{4}\.\d{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)
_DOI_RE = re.compile(
    r"(?:(?:doi:\s*|https?://(?:dx\.)?doi\.org/|/doi/(?:(?:abs|full|pdf|epdf)/)?)|(?<![/\w]))(10\.\d{4,9}/[^\s<>\"']+)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"(https?://\S+)")
_PAPER_INTENT_RE = re.compile(r"\b(paper|review|summarize|read|zotero|article|preprint|study)\b", re.IGNORECASE)
_PAPER_HOSTS = frozenset(
    {
        "arxiv.org",
        "biorxiv.org",
        "medrxiv.org",
        "openreview.net",
        "aclanthology.org",
        "proceedings.neurips.cc",
        "proceedings.mlr.press",
        "nature.com",
        "science.org",
        "ieeexplore.ieee.org",
        "dl.acm.org",
        "link.springer.com",
        "sciencedirect.com",
        "onlinelibrary.wiley.com",
        "pmc.ncbi.nlm.nih.gov",
        "pubmed.ncbi.nlm.nih.gov",
    }
)


@dataclass(frozen=True, slots=True)
class PaperInput:
    identity: str
    source: str
    pdf_path: str | None = None
    arxiv_id: str | None = None
    doi: str | None = None
    url: str | None = None


def _clean_title(text: str) -> str:
    return " ".join(text.split())


def _truncate_utf8(text: str, max_bytes: int = 8000) -> str:
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def _bound_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    bounded = dict(metadata)
    if isinstance(bounded.get("authors"), list):
        bounded["authors"] = [str(a)[:120] for a in bounded["authors"][:40]]
    if bounded.get("abstract"):
        bounded["abstract"] = _truncate_utf8(str(bounded["abstract"]), 4000)
    return bounded


def _is_paper_url(url: str, user_message: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.path.lower().endswith(".pdf"):
        return True
    if any(host == domain or host.endswith(f".{domain}") for domain in _PAPER_HOSTS):
        return True
    return bool(_PAPER_INTENT_RE.search(user_message))


def detect_paper_input(user_message: str) -> PaperInput | None:
    """Detect whether a user message submits a paper PDF, arXiv ID, DOI, or paper URL."""
    if match := _PDF_ATTACHED_RE.search(user_message):
        rel_path = match.group(1) or match.group(2)
        if ".." not in rel_path:
            return PaperInput(identity=rel_path, source=rel_path, pdf_path=rel_path)
    if match := _ARXIV_RE.search(user_message):
        arxiv_id = match.group(1)
        return PaperInput(
            identity=f"arxiv:{arxiv_id}",
            source=f"https://arxiv.org/abs/{arxiv_id}",
            arxiv_id=arxiv_id,
            url=f"https://arxiv.org/abs/{arxiv_id}",
        )
    if match := _DOI_RE.search(user_message):
        doi = match.group(1).split("?", 1)[0].split("#", 1)[0].rstrip(".,;)>]")
        return PaperInput(
            identity=f"doi:{doi.lower()}",
            source=f"https://doi.org/{doi}",
            doi=doi,
            url=f"https://doi.org/{doi}",
        )
    if match := _URL_RE.search(user_message):
        url = match.group(1).rstrip(".,;)>]")
        if _is_paper_url(url, user_message):
            return PaperInput(identity=f"url:{url}", source=url, url=url)
    return None


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.authors: list[str] = []
        self.doi = ""
        self.date = ""
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if lower != "meta":
            return
        values = dict(attrs)
        name = (values.get("name") or values.get("property") or "").lower()
        content = _clean_title(values.get("content") or "")
        if not content:
            return
        if name in ("citation_title", "dc.title", "og:title") and not self.title:
            self.title = content
        elif name == "citation_author":
            self.authors.append(content)
        elif name == "citation_doi" and not self.doi:
            self.doi = content
        elif name in ("citation_publication_date", "citation_date") and not self.date:
            self.date = content

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and (cleaned := _clean_title(data)):
            self._chunks.append(cleaned)

    @property
    def body_text(self) -> str:
        return "\n".join(self._chunks)


def _resolve_arxiv_metadata(arxiv_id: str) -> dict[str, Any]:
    _, _, body = safe_get(f"https://export.arxiv.org/api/query?id_list={quote(arxiv_id)}", timeout=15)
    root = ET.fromstring(body)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = root.find("a:entry", ns)
    if entry is None:
        return {}
    title = _clean_title(entry.findtext("a:title", "", ns) or "")
    abstract = _clean_title(entry.findtext("a:summary", "", ns) or "")
    published = (entry.findtext("a:published", "", ns) or "")[:10]
    authors = [_clean_title(name) for el in entry.findall("a:author/a:name", ns) if (name := el.text) and name.strip()]
    return {
        "title": title,
        "authors": authors,
        "date": published,
        "abstract": abstract,
        "arxiv": f"https://arxiv.org/abs/{arxiv_id}",
        "doi": f"10.48550/arXiv.{arxiv_id}",
        "url": f"https://arxiv.org/abs/{arxiv_id}",
    }


def _resolve_crossref_metadata(doi: str) -> dict[str, Any]:
    _, _, body = safe_get(f"https://api.crossref.org/works/{quote(doi, safe='/')}", timeout=15)
    msg = json.loads(body.decode("utf-8")).get("message", {})
    titles = msg.get("title") or []
    title = _clean_title(str(titles[0])) if titles else ""
    authors = [
        _clean_title(f"{a.get('given', '')} {a.get('family', '')}")
        for a in msg.get("author", [])
        if isinstance(a, dict) and (a.get("given") or a.get("family"))
    ]
    abstract = _clean_title(re.sub(r"<[^>]+>", " ", str(msg.get("abstract", ""))))
    parts = (msg.get("published-print") or msg.get("published-online") or {}).get("date-parts", [[]])
    date_str = "-".join(str(p).zfill(2) for p in parts[0]) if parts and parts[0] else ""
    return {
        "title": title,
        "authors": authors,
        "date": date_str,
        "abstract": abstract,
        "doi": doi,
        "url": str(msg.get("URL") or f"https://doi.org/{doi}"),
    }


def _resolve_html_metadata(url: str) -> dict[str, Any]:
    final_url, kind, body = safe_get(url, timeout=15)
    if kind not in ("text/html", "application/xhtml+xml"):
        return {}
    parser = _MetaParser()
    parser.feed(body.decode("utf-8", errors="replace"))
    if not parser.title:
        return {}
    result: dict[str, Any] = {
        "title": parser.title,
        "authors": parser.authors,
        "date": parser.date,
        "doi": parser.doi,
        "url": final_url,
    }
    if len(parser.body_text) >= 400:
        result["web_text"] = _truncate_utf8(parser.body_text, 8000)
    return result


def _resolve_metadata(paper: PaperInput) -> dict[str, Any]:
    try:
        if paper.arxiv_id:
            return _resolve_arxiv_metadata(paper.arxiv_id)
        if paper.doi:
            return _resolve_crossref_metadata(paper.doi)
        if paper.url:
            return _resolve_html_metadata(paper.url)
    except (OSError, http.client.HTTPException, ValueError, ET.ParseError) as exc:
        logger.warning("Paper metadata lookup failed for %s (%s)", paper.identity, type(exc).__name__)
        return {}
    return {}
