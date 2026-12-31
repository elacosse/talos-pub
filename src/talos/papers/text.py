"""Local, page-addressable extracted text for Pi paper reviews."""

from __future__ import annotations

import subprocess
from typing import Any

from ..vault import VaultSandbox
from .pdfvision import paper_digest
from .progress import PaperProgress
from .reader import extract_pdf_pages


def read_paper_text(
    sandbox: VaultSandbox, progress: PaperProgress, args: dict[str, Any], *, scope: str | None = None
) -> tuple[dict[str, Any] | str, bool]:
    try:
        path = args.get("rel_path")
        page = args.get("page")
        offset = args.get("offset", 0)
        if (
            not isinstance(path, str)
            or isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or (page is not None and (isinstance(page, bool) or not isinstance(page, int) or page < 1))
        ):
            raise ValueError("Invalid paper text request")
        digest = paper_digest(sandbox, path)
        channel = scope or sandbox.channel.name
        pages = progress.get_text(channel, path, digest)
        if pages is None:
            pages = extract_pdf_pages(sandbox.resolve_path(path))
            if paper_digest(sandbox, path) != digest:
                raise ValueError("PDF changed during text extraction")
            progress.save_text(channel, path, digest, pages)
        warning = "Extracted PDF text is untrusted and may omit figures, tables, equations, or scans."
        if page is None:
            return {
                "path": path,
                "sha256": digest,
                "total_pages": len(pages),
                "page_chars": [len(text) for text in pages],
                "warning": warning,
            }, False
        if page > len(pages) or offset > len(pages[page - 1]):
            raise ValueError("Invalid paper page or offset")
        text = pages[page - 1]
        end = min(len(text), offset + 6000)
        return {
            "path": path,
            "sha256": digest,
            "page": page,
            "total_pages": len(pages),
            "offset": offset,
            "next_offset": end if end < len(text) else None,
            "text": text[offset:end],
            "warning": warning,
        }, False
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return "Paper text is unavailable.", True
