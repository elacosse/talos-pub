"""Durable, channel-scoped state for a paper review before and after acquisition."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

STAGES = frozenset({"identify", "source", "review", "publish", "complete", "blocked"})


def _encode(value: dict[str, Any]) -> str:
    data = json.dumps(value, ensure_ascii=False)
    if len(data.encode("utf-8")) > 16384:
        raise ValueError("Paper job data exceeds the size limit")
    return data


class PaperJobs:
    """Store progress and leases independently of any acquired PDF."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS paper_jobs (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL, identity TEXT NOT NULL,
                    source TEXT NOT NULL, stage TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(channel, identity)
                );
                CREATE TABLE IF NOT EXISTS paper_job_receipts (
                    job_id TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(job_id, kind),
                    FOREIGN KEY(job_id) REFERENCES paper_jobs(id)
                );
            """)

    def create(self, channel: str, identity: str, source: str) -> str:
        if not channel or not identity or len(identity) > 2048 or len(source) > 4096:
            raise ValueError("Invalid paper identity")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO paper_jobs (id, channel, identity, source, stage) VALUES (?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, channel, identity, source, "identify"),
            )
            return str(
                db.execute("SELECT id FROM paper_jobs WHERE channel=? AND identity=?", (channel, identity)).fetchone()[
                    0
                ]
            )

    def get(self, channel: str, job_id: str) -> dict[str, Any] | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM paper_jobs WHERE channel=? AND id=?", (channel, job_id)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["metadata"] = json.loads(result["metadata"])
            result["receipts"] = {
                item[0]: json.loads(item[1])
                for item in db.execute("SELECT kind, data FROM paper_job_receipts WHERE job_id=?", (job_id,))
            }
            return result

    def recent(self, channel: str) -> list[dict[str, str]]:
        with closing(sqlite3.connect(self.db_path)) as db:
            return [
                {"id": row[0], "identity": row[1], "stage": row[2]}
                for row in db.execute(
                    "SELECT id,identity,stage FROM paper_jobs WHERE channel=? ORDER BY rowid DESC LIMIT 20", (channel,)
                )
            ]

    def update(self, channel: str, job_id: str, *, stage: str, metadata: dict[str, Any]) -> None:
        if stage not in STAGES:
            raise ValueError("Invalid paper stage")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            changed = db.execute(
                "UPDATE paper_jobs SET stage=?, metadata=? WHERE channel=? AND id=?",
                (stage, _encode(metadata), channel, job_id),
            ).rowcount
            if not changed:
                raise ValueError("Paper job not found")

    def receipt(self, channel: str, job_id: str, kind: str, data: dict[str, Any]) -> None:
        if not kind or len(kind) > 100:
            raise ValueError("Invalid receipt kind")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            changed = db.execute(
                "INSERT OR REPLACE INTO paper_job_receipts (job_id,kind,data) "
                "SELECT id,?,? FROM paper_jobs WHERE channel=? AND id=?",
                (kind, _encode(data), channel, job_id),
            ).rowcount
            if not changed:
                raise ValueError("Paper job not found")
