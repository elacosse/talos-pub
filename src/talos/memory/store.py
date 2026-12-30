"""Vault Markdown memory storage with scope isolation, locking, atomic writes, and transactional overlays."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

_TOPIC_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")
_CHANNEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_LOCKS_GUARD = threading.Lock()
_SCOPE_LOCKS: dict[str, threading.Lock] = {}


class MemoryConflictError(RuntimeError):
    """Raised when a memory file was modified externally during a dreaming pass."""


def _scope_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _SCOPE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SCOPE_LOCKS[key] = lock
        return lock


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _sha256_text(path.read_text(encoding="utf-8"))


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".talos-mem-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        dir_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def validate_topic_name(name: str) -> str:
    cleaned = name.strip()
    if cleaned == "index":
        return "index"
    if cleaned and "." not in cleaned:
        cleaned = f"{cleaned}.md"
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or not _TOPIC_NAME_RE.match(cleaned):
        raise ValueError(
            "Memory note name must be 'index', a bare topic stem, or a single-level '.md' filename (letters, digits, '.', '_', '-')."
        )
    return cleaned


def _validate_channel_name(channel_name: str | None) -> str:
    if not channel_name or not _CHANNEL_NAME_RE.match(channel_name) or ".." in channel_name:
        raise ValueError(f"Invalid channel name for memory scope: {channel_name!r}")
    return channel_name


def hash_channel_contents(contents: dict[str, str]) -> str:
    hasher = hashlib.sha256()
    for ch in sorted(contents):
        hasher.update(ch.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(contents[ch].encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


class MemoryStore:
    def __init__(
        self, vault_root: Path | str, memory_dir: str = "Agents/Memory", *, db_path: Path | str | None = None
    ) -> None:
        self.vault_root = Path(vault_root).expanduser().resolve()
        self.memory_dir = memory_dir.strip().replace("\\", "/").strip("/")
        raw_root = self.vault_root / self.memory_dir
        self.memory_root = raw_root.resolve()
        if not self.memory_root.is_relative_to(self.vault_root):
            raise PermissionError("Memory directory escapes vault root.")
        self.db_path = str(db_path) if db_path is not None else None
        if self.db_path is not None:
            from .state import MemoryDreamStateStore

            MemoryDreamStateStore(self.db_path)

    @contextlib.contextmanager
    def _locked_scope(self, lock_key: str) -> Iterator[None]:
        locks_dir = self.memory_root / ".locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        lock_file = locks_dir / f"{_sha256_text(lock_key)[:16]}.lock"
        with _scope_lock(lock_key), lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                self._recover_locked(lock_key)
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _recover_locked(self, lock_key: str) -> None:
        if self.db_path is None:
            return
        with contextlib.closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
            row = conn.execute("SELECT payload FROM memory_dream_journal WHERE scope_key = ?", (lock_key,)).fetchone()
            if row is None:
                return
            journal = json.loads(row[0])
            scope, channel = journal["scope"], journal["channel"]
            if self._scope_paths(scope, channel)[2] != lock_key:
                raise MemoryConflictError("Invalid pending memory journal scope.")
            for item in journal["operations"]:
                target, _, _ = self._resolve_target(scope, channel, item["name"])
                current = _sha256_file(target)
                desired = _sha256_text(item["content"]) if item["content"] is not None else None
                if current == desired:
                    continue
                if current != item["previous"]:
                    raise MemoryConflictError(f"Memory file '{target.name}' changed during recovery.")
                if item["content"] is None:
                    target.unlink(missing_ok=True)
                    dir_fd = os.open(target.parent, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                else:
                    _atomic_write(target, item["content"])
            for item in journal["operations"]:
                target, _, _ = self._resolve_target(scope, channel, item["name"])
                desired = _sha256_text(item["content"]) if item["content"] is not None else None
                if _sha256_file(target) != desired:
                    raise MemoryConflictError(f"Memory file '{target.name}' changed during recovery.")
            state_scope = f"channel:{channel}" if scope == "channel" else "global"
            conn.execute(
                "INSERT INTO memory_dream_state (scope, last_message_id, last_input_hash, last_dream_at, last_status) "
                "VALUES (?, ?, ?, ?, 'ok') ON CONFLICT(scope) DO UPDATE SET "
                "last_message_id=excluded.last_message_id, last_input_hash=excluded.last_input_hash, "
                "last_dream_at=excluded.last_dream_at, last_status='ok', last_error='', batch_cap=0, blocked_message_id=0",
                (
                    state_scope,
                    journal["message_id"],
                    journal["input_hash"],
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                ),
            )
            conn.execute("DELETE FROM memory_dream_journal WHERE scope_key = ?", (lock_key,))

    def commit_dream_overlay(
        self,
        scope: str,
        channel_name: str | None,
        snapshot: dict[Path, str | None],
        overlay: dict[Path, str | None],
        message_id: int,
        input_hash: str = "",
    ) -> None:
        if self.db_path is None:
            raise ValueError("Dream commits require a state database.")
        _, _, lock_key = self._scope_paths(scope, channel_name)
        with self._locked_scope(lock_key):
            operations = []
            index_path, _, _ = self._scope_paths(scope, channel_name)
            for path, content in overlay.items():
                name = "index" if path == index_path.resolve() else path.name
                target, _, _ = self._resolve_target(scope, channel_name, name)
                if target != path:
                    raise PermissionError("Invalid memory journal target.")
                if _sha256_file(target) != snapshot.get(target):
                    raise MemoryConflictError(f"Memory file '{target.name}' changed externally during dreaming.")
                operations.append({"name": name, "previous": snapshot.get(target), "content": content})
            payload = {
                "scope": scope,
                "channel": channel_name,
                "message_id": message_id,
                "input_hash": input_hash,
                "operations": operations,
            }
            with contextlib.closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
                conn.execute(
                    "INSERT INTO memory_dream_journal (scope_key, payload) VALUES (?, ?)",
                    (lock_key, json.dumps(payload)),
                )
            self._recover_locked(lock_key)

    def recover_scope(self, scope: str, channel_name: str | None = None) -> None:
        _, _, lock_key = self._scope_paths(scope, channel_name)
        with self._locked_scope(lock_key):
            pass

    def read_consistent(self, scope: str, channel_name: str | None = None, name: str = "index") -> str:
        _, _, lock_key = self._scope_paths(scope, channel_name)
        with self._locked_scope(lock_key):
            return self.read(scope, channel_name, name)

    def _scope_paths(self, scope: str, channel_name: str | None = None) -> tuple[Path, Path, str]:
        if scope == "global":
            return self.memory_root / "global.md", self.memory_root / "global", f"{self.memory_root}:global"
        if scope == "channel":
            ch = _validate_channel_name(channel_name)
            return (
                self.memory_root / "channels" / f"{ch}.md",
                self.memory_root / "channels" / ch,
                f"{self.memory_root}:channel:{ch}",
            )
        raise ValueError("Memory scope must be 'global' or 'channel'.")

    def _assert_contained(self, target: Path, expected_parent: Path) -> Path:
        current = target
        while current != self.memory_root and current != current.parent:
            if current.is_symlink():
                raise PermissionError("Symlinks are not permitted inside the memory directory.")
            current = current.parent
        resolved = target.resolve()
        if resolved.parent != expected_parent.resolve() or not resolved.is_relative_to(self.memory_root):
            raise PermissionError("Memory path escapes its scope directory.")
        return resolved

    def _resolve_target(
        self, scope: str, channel_name: str | None = None, name: str = "index"
    ) -> tuple[Path, str, str]:
        validated = validate_topic_name(name)
        index_path, topics_dir, lock_key = self._scope_paths(scope, channel_name)
        if validated == "index":
            resolved = self._assert_contained(index_path, index_path.parent)
        else:
            resolved = self._assert_contained(topics_dir / validated, topics_dir)
        return resolved, lock_key, validated

    def snapshot_scope(self, scope: str, channel_name: str | None = None) -> dict[Path, str | None]:
        index_path, topics_dir, _ = self._scope_paths(scope, channel_name)
        snapshot: dict[Path, str | None] = {}
        resolved_index = self._assert_contained(index_path, index_path.parent)
        snapshot[resolved_index] = _sha256_file(resolved_index)
        for topic_name in self.list_topics(scope, channel_name):
            resolved_topic = self._assert_contained(topics_dir / topic_name, topics_dir)
            snapshot[resolved_topic] = _sha256_file(resolved_topic)
        return snapshot

    def _current_text(self, target: Path, overlay: dict[Path, str | None] | None) -> str | None:
        if overlay is not None and target in overlay:
            return overlay[target]
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8")

    def list_topics(
        self,
        scope: str,
        channel_name: str | None = None,
        *,
        overlay: dict[Path, str | None] | None = None,
    ) -> list[str]:
        _, topics_dir, _ = self._scope_paths(scope, channel_name)
        names: set[str] = set()
        if topics_dir.is_dir() and not topics_dir.is_symlink():
            expected_parent = topics_dir.resolve()
            for entry in topics_dir.iterdir():
                if (
                    entry.is_file()
                    and not entry.is_symlink()
                    and _TOPIC_NAME_RE.match(entry.name)
                    and entry.resolve().parent == expected_parent
                ):
                    names.add(entry.name)
        if overlay is not None:
            resolved_dir = topics_dir.resolve()
            for path, content in overlay.items():
                if path.parent == resolved_dir:
                    if content is None:
                        names.discard(path.name)
                    else:
                        names.add(path.name)
        return sorted(names)

    def list_notes(
        self,
        scope: str,
        channel_name: str | None = None,
        *,
        overlay: dict[Path, str | None] | None = None,
    ) -> dict[str, Any]:
        index_path, _, _ = self._resolve_target(scope, channel_name, "index")
        return {
            "scope": scope,
            "index_exists": self._current_text(index_path, overlay) is not None,
            "topics": self.list_topics(scope, channel_name, overlay=overlay),
        }

    def read(
        self,
        scope: str,
        channel_name: str | None = None,
        name: str = "index",
        *,
        overlay: dict[Path, str | None] | None = None,
    ) -> str:
        target, _, validated = self._resolve_target(scope, channel_name, name)
        text = self._current_text(target, overlay)
        if text is None:
            if validated == "index":
                return ""
            raise FileNotFoundError(f"Memory topic note not found: '{validated}'")
        return text

    def append(
        self,
        scope: str,
        entry: str,
        channel_name: str | None = None,
        name: str = "index",
        *,
        today: str | None = None,
        overlay: dict[Path, str | None] | None = None,
    ) -> str:
        cleaned = entry.strip()
        if not cleaned:
            raise ValueError("Memory entry cannot be empty.")
        stamp = today or date.today().isoformat()
        line = cleaned if cleaned.startswith(("- [", "[")) else f"- [{stamp}] {cleaned}"
        target, lock_key, _ = self._resolve_target(scope, channel_name, name)
        if overlay is not None:
            existing = self._current_text(target, overlay) or ""
            updated = f"{existing}\n{line}\n" if (existing and not existing.endswith("\n")) else f"{existing}{line}\n"
            overlay[target] = updated
            return target.name
        with self._locked_scope(lock_key):
            existing = target.read_text(encoding="utf-8") if target.is_file() else ""
            updated = f"{existing}\n{line}\n" if (existing and not existing.endswith("\n")) else f"{existing}{line}\n"
            _atomic_write(target, updated)
        return target.name

    def write(
        self,
        scope: str,
        content: str,
        channel_name: str | None = None,
        name: str = "index",
        *,
        allow_overwrite_index: bool = False,
        overlay: dict[Path, str | None] | None = None,
    ) -> str:
        target, lock_key, validated = self._resolve_target(scope, channel_name, name)
        if overlay is not None:
            current = self._current_text(target, overlay)
            if validated == "index" and not allow_overwrite_index and current and current.strip():
                raise PermissionError(
                    "Cannot overwrite a non-empty memory index during a live turn; use memory_append or memory_edit."
                )
            overlay[target] = content
            return target.name
        with self._locked_scope(lock_key):
            if (
                validated == "index"
                and not allow_overwrite_index
                and target.is_file()
                and target.read_text(encoding="utf-8").strip()
            ):
                raise PermissionError(
                    "Cannot overwrite a non-empty memory index during a live turn; use memory_append or memory_edit."
                )
            _atomic_write(target, content)
        return target.name

    def edit(
        self,
        scope: str,
        old_text: str,
        new_text: str,
        channel_name: str | None = None,
        name: str = "index",
        *,
        overlay: dict[Path, str | None] | None = None,
    ) -> str:
        if not old_text:
            raise ValueError("Target text 'old_text' cannot be empty.")
        target, lock_key, validated = self._resolve_target(scope, channel_name, name)
        if overlay is not None:
            current = self._current_text(target, overlay)
            if current is None:
                raise FileNotFoundError(f"Memory file not found: '{validated}'")
            if old_text not in current:
                raise ValueError(f"Target text not found in memory file '{validated}'.")
            overlay[target] = current.replace(old_text, new_text, 1)
            return target.name
        with self._locked_scope(lock_key):
            if not target.is_file():
                raise FileNotFoundError(f"Memory file not found: '{validated}'")
            current = target.read_text(encoding="utf-8")
            if old_text not in current:
                raise ValueError(f"Target text not found in memory file '{validated}'.")
            _atomic_write(target, current.replace(old_text, new_text, 1))
        return target.name

    def delete(
        self,
        scope: str,
        name: str,
        channel_name: str | None = None,
        *,
        overlay: dict[Path, str | None] | None = None,
    ) -> str:
        target, lock_key, validated = self._resolve_target(scope, channel_name, name)
        if validated == "index":
            raise PermissionError("Cannot delete the memory index file.")
        if overlay is not None:
            if self._current_text(target, overlay) is None:
                raise FileNotFoundError(f"Memory topic note not found: '{validated}'")
            overlay[target] = None
            return target.name
        with self._locked_scope(lock_key):
            if not target.is_file():
                raise FileNotFoundError(f"Memory topic note not found: '{validated}'")
            target.unlink()
        return target.name

    def render_bounded_index(
        self,
        scope: str,
        channel_name: str | None = None,
        *,
        max_lines: int,
        max_chars: int,
    ) -> tuple[str, bool]:
        text = self.read(scope, channel_name, "index")
        if not text.strip():
            return "", False
        lines = text.splitlines()
        truncated = False
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            truncated = True
        rendered = "\n".join(lines)
        if len(rendered) > max_chars:
            rendered = rendered[:max_chars].rstrip()
            truncated = True
        return rendered, truncated
