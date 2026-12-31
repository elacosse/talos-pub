"""Durable, channel-scoped checkpoints for local paper reviews."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


class PaperProgress:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS paper_review_pages (
                    channel TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
                    page INTEGER NOT NULL, total INTEGER NOT NULL,
                    PRIMARY KEY(channel, path, digest, page)
                );
                CREATE TABLE IF NOT EXISTS paper_review_text (
                    channel TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
                    page INTEGER NOT NULL, text TEXT NOT NULL,
                    PRIMARY KEY(channel, path, digest, page)
                );
            """)

    def record_pages(self, channel: str, path: str, digest: str, total: int, pages: list[int]) -> None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executemany(
                "INSERT OR REPLACE INTO paper_review_pages (channel,path,digest,page,total) VALUES (?,?,?,?,?)",
                [(channel, path, digest, page, total) for page in pages],
            )

    def save_text(self, channel: str, path: str, digest: str, pages: list[str]) -> None:
        if not pages or len(pages) > 128 or sum(map(len, pages)) > 2_000_000:
            raise ValueError("Extracted paper text exceeds the local cache limits")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executemany(
                "INSERT OR REPLACE INTO paper_review_text VALUES (?,?,?,?,?)",
                [(channel, path, digest, page, text) for page, text in enumerate(pages, 1)],
            )

    def get_text(self, channel: str, path: str, digest: str) -> list[str] | None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            rows = db.execute(
                "SELECT text FROM paper_review_text WHERE channel=? AND path=? AND digest=? ORDER BY page",
                (channel, path, digest),
            ).fetchall()
        return [row[0] for row in rows] if rows else None

    def get(self, channel: str, path: str, digest: str) -> dict[str, Any]:
        with closing(sqlite3.connect(self.db_path)) as db:
            pages = db.execute(
                "SELECT page,total FROM paper_review_pages WHERE channel=? AND path=? AND digest=? ORDER BY page",
                (channel, path, digest),
            ).fetchall()
        return {
            "pages_supplied": [row[0] for row in pages],
            "coverage_note": "These pages were rendered for the agent; delivery and interpretation are not verified.",
            "total_pages": pages[0][1] if pages else None,
        }
