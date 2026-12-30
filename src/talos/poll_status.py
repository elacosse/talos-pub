import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def read_poll_status(path: Path) -> dict[str, dict[str, Any]]:
    """Read health without creating or altering the database."""
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='poll_status'").fetchone():
            return {}
        rows = conn.execute("SELECT * FROM poll_status").fetchall()
    return {str(row["integration"]): dict(row) for row in rows}


def status_for(record: dict[str, Any] | None, *, enabled: bool, credentials: bool) -> str:
    if not enabled:
        return "disabled"
    if not credentials:
        return "missing credentials"
    return str(record["state"]) if record else "never run"


def read_granola_conflicts(path: Path) -> list[str]:
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='granola_conflicts'").fetchone():
            return []
        return [str(row[0]) for row in conn.execute("SELECT rel_path FROM granola_conflicts ORDER BY rel_path")]
