"""Read scoped PDF attachments and extract page-bounded text."""

from __future__ import annotations

from pathlib import Path

from ..bounded_process import run_bounded
from ..vault import VaultSandbox

MAX_MODEL_PDF_BYTES = 49 * 1024 * 1024
MAX_EXTRACTED_BYTES = 8 * 1024 * 1024
PDF_TEXT_TIMEOUT = 120.0


def read_model_pdf(sandbox: VaultSandbox, rel_path: str) -> bytes:
    """Read an authorized, size-bounded PDF for local or remote model input."""
    path = sandbox.resolve_path(rel_path)
    with path.open("rb") as pdf:
        data = pdf.read(MAX_MODEL_PDF_BYTES + 1)
    if len(data) > MAX_MODEL_PDF_BYTES:
        raise ValueError("PDF exceeds the 49 MiB model input limit")
    if not data.startswith(b"%PDF-"):
        raise ValueError("File is not a PDF")
    return data


def extract_pdf_pages(path: Path) -> list[str]:
    """Use Poppler's page separators to preserve page boundaries."""
    data = run_bounded(
        ["pdftotext", "-layout", str(path), "-"], max_bytes=MAX_EXTRACTED_BYTES, timeout=PDF_TEXT_TIMEOUT
    )
    pages = data.decode("utf-8", errors="replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    if not pages:
        raise ValueError("PDF contains no readable pages")
    return pages
