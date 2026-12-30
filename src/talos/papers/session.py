"""Paper-specific tools and per-turn state for the Pi broker."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..backends.mcp_broker import ToolOutput
from ..conversation_store import ConversationStore
from ..vault import VaultSandbox
from .pdfvision import inspect_page, inspect_pages
from .progress import PaperProgress
from .text import read_paper_text


@dataclass
class _Paper:
    digest: str
    total: int | None = None
    pages: set[int] = field(default_factory=set)


class PaperSession:
    """Route paper tools and track only this turn's authorized documents."""

    def __init__(self, sandbox: VaultSandbox, store: ConversationStore) -> None:
        self.sandbox = sandbox
        self.store = store
        self.progress = PaperProgress(store.db_path)
        self.scope = f"{sandbox.channel.name}:{store.get_epoch(sandbox.channel.name)}"
        self.papers: dict[str, _Paper] = {}

    def _activate(self, path: str, digest: str) -> _Paper:
        paper = self.papers.get(path)
        if paper is None or paper.digest != digest:
            paper = self.papers[path] = _Paper(digest)
        return paper

    def execute(self, name: str, args: dict[str, Any]) -> ToolOutput:
        if name == "paper_text":
            content, failed = read_paper_text(self.sandbox, self.progress, args, scope=self.scope)
            if not failed and isinstance(content, dict):
                self._activate(content["path"], content["sha256"])
            return json.dumps(content, ensure_ascii=False) if isinstance(content, dict) else content, failed
        content, failed = (
            inspect_page(self.sandbox, args) if name == "view_paper_page" else inspect_pages(self.sandbox, args)
        )
        if not failed and isinstance(content, list):
            try:
                validated = []
                for block in content[::2]:
                    metadata = json.loads(block["text"].split("\n", 1)[1])
                    path, digest = metadata["path"], metadata["sha256"]
                    total, page = metadata["total_pages"], metadata["page"]["page"]
                    if (
                        not isinstance(path, str)
                        or not isinstance(digest, str)
                        or not isinstance(total, int)
                        or not isinstance(page, int)
                        or not 1 <= page <= total
                    ):
                        raise ValueError("Invalid page metadata")
                    validated.append((path, digest, total, page))
                if not validated:
                    raise ValueError("No PDF page metadata")
                path, digest, total, _ = validated[0]
                if any((p, d, t) != (path, digest, total) for p, d, t, _ in validated):
                    raise ValueError("Mixed PDF page metadata")
                self.progress.record_pages(self.scope, path, digest, total, [page for _, _, _, page in validated])
                paper = self._activate(path, digest)
                if paper.total != total:
                    paper.total = total
                    paper.pages.clear()
                paper.pages.update(page for _, _, _, page in validated)
            except (ValueError, TypeError, KeyError, IndexError):
                failed = True
                content = "PDF page metadata could not be verified."
        self.store.log_tool_call(
            self.sandbox.channel.name,
            name,
            json.dumps(args, ensure_ascii=False),
            json.dumps(content, ensure_ascii=False, default=str),
            is_error=failed,
        )
        return content, failed

    def coverage(self) -> str:
        lines = [
            f"{path}: {len(p.pages)}/{p.total} pages supplied" for path, p in self.papers.items() if p.total is not None
        ]
        return "\n" + "\n".join(lines) if lines else ""
