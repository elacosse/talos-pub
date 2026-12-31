"""Granola API client, Markdown note rendering, conflict tracking, and poller."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import os
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
import yaml

from .config import ChannelConfig, Config, normalize_rel_path
from .conversation_store import ConversationStore
from .vault import VaultSandbox

GRANOLA_API_BASE = "https://public-api.granola.ai/v1"
logger = logging.getLogger(__name__)


class GranolaBackoff(Exception):
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        super().__init__("Granola requested a retry delay")


class GranolaConflict(Exception):
    """A meeting note contains changes that must not be overwritten."""

    def __init__(self, message: str, rel_path: str = "", content_hash: str = "") -> None:
        super().__init__(message)
        self.rel_path = rel_path
        self.content_hash = content_hash


def granola_retry_delay(value: str | None) -> float:
    if not value:
        return 60.0
    try:
        delay = float(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return 60.0
            delay = (parsed - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 60.0
    return max(0.0, delay) if math.isfinite(delay) else 60.0


class GranolaClient:
    def __init__(
        self,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key = api_key or os.environ.get("GRANOLA_API_KEY", "")
        self._client = http_client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    @contextlib.contextmanager
    def _client_ctx(self) -> Iterator[httpx.Client]:
        if self._client is not None:
            yield self._client
        else:
            with httpx.Client(timeout=20.0) as client:
                yield client

    def _get(self, client: httpx.Client, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        attempt = 0
        while True:
            resp = client.get(url, headers=self._headers(), params=params)
            if resp.status_code not in (429, 503):
                return resp
            wait_sec = granola_retry_delay(resp.headers.get("Retry-After"))
            attempt += 1
            if attempt >= 3 or wait_sec > 2:
                raise GranolaBackoff(max(wait_sec, 60.0))
            time.sleep(wait_sec)

    def list_folders(self) -> list[dict[str, Any]]:
        folders: list[dict[str, Any]] = []
        cursor: str | None = None
        with self._client_ctx() as client:
            while True:
                params: dict[str, Any] = {"cursor": cursor} if cursor else {}
                resp = self._get(client, f"{GRANOLA_API_BASE}/folders", params=params)
                resp.raise_for_status()
                data: dict[str, Any] = resp.json()
                folders.extend(data.get("folders", data.get("data", [])))
                if not data.get("hasMore") or not data.get("cursor"):
                    break
                cursor = str(data["cursor"])
        return folders

    def list_notes(self, limit: int | None = None, folder_id: str | None = None) -> list[dict[str, Any]]:
        notes: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        with self._client_ctx() as client:
            while True:
                page_size = min(limit - len(notes), 30) if limit is not None else 30
                params: dict[str, Any] = {"page_size": max(page_size, 1)}
                if folder_id:
                    params["folder_id"] = folder_id
                if cursor:
                    params["cursor"] = cursor
                resp = self._get(client, f"{GRANOLA_API_BASE}/notes", params=params)
                resp.raise_for_status()
                data: dict[str, Any] = resp.json()
                notes.extend(data.get("notes", data.get("data", [])))
                if (limit is not None and len(notes) >= limit) or not data.get("hasMore"):
                    break
                cursor = str(data.get("cursor") or "")
                if not cursor or cursor in seen_cursors:
                    raise RuntimeError("Granola pagination returned a missing or repeated cursor")
                seen_cursors.add(cursor)
        return notes[:limit] if limit is not None else notes

    def fetch_note_with_transcript(self, note_id: str) -> dict[str, Any]:
        with self._client_ctx() as client:
            resp = self._get(
                client,
                f"{GRANOLA_API_BASE}/notes/{note_id}",
                params={"include": "transcript"},
            )
            if resp.status_code == 413:
                note_resp = self._get(client, f"{GRANOLA_API_BASE}/notes/{note_id}")
                note_resp.raise_for_status()
                note_data: dict[str, Any] = dict(note_resp.json())
                tr_resp = self._get(client, f"{GRANOLA_API_BASE}/notes/{note_id}/transcript")
                tr_resp.raise_for_status()
                tr_data: dict[str, Any] = dict(tr_resp.json())
                note_data["transcript"] = tr_data.get("transcript", tr_data.get("segments", []))
                return note_data
            resp.raise_for_status()
            return dict(resp.json())


def slugify_title(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:60] or "meeting"


def _format_speaker(raw_speaker: Any) -> str:
    if isinstance(raw_speaker, dict):
        name = str(raw_speaker.get("name") or raw_speaker.get("detected_speaker_name") or "").strip()
        if name:
            return name
        if raw_speaker.get("attribution") == "me":
            return "Me"
        return str(raw_speaker.get("source") or "Speaker").strip()
    return str(raw_speaker or "Speaker").strip()


def render_granola_markdown(note: dict[str, Any]) -> tuple[str, str]:
    note_id = str(note.get("id", "unknown"))
    title = str(note.get("title") or "Untitled Meeting").strip()
    created_raw = str(note.get("created_at") or datetime.now().astimezone().isoformat())
    date_prefix = created_raw[:10] if len(created_raw) >= 10 else datetime.now().strftime("%Y-%m-%d")
    summary_md = str(note.get("summary_markdown") or note.get("summary") or "").strip()
    folders_raw = note.get("folder_membership")
    folder_name = (
        str(folders_raw[0].get("name") or "").strip()
        if isinstance(folders_raw, list) and folders_raw and isinstance(folders_raw[0], dict)
        else ""
    )

    transcript_raw = note.get("transcript") or []
    transcript_lines: list[str] = []
    if isinstance(transcript_raw, list):
        for seg in transcript_raw:
            if isinstance(seg, dict):
                speaker = _format_speaker(seg.get("speaker"))
                text = str(seg.get("text") or "").strip()
                if text:
                    transcript_lines.append(f"> **{speaker}**: {text}")
            elif str(seg).strip():
                transcript_lines.append(f"> {str(seg).strip()}")
    elif isinstance(transcript_raw, str) and transcript_raw.strip():
        for line in transcript_raw.strip().splitlines():
            transcript_lines.append(f"> {line}")

    callout_body = "\n".join(transcript_lines) if transcript_lines else "> *(No transcript segments)*"
    markdown = (
        f"---\n"
        f"created: {date_prefix}\n"
        f"updated: {date_prefix}\n"
        f'granola_id: "{note_id}"\n'
        f'granola_folder: "{folder_name}"\n'
        f"categories:\n"
        f'  - "[[Granola]]"\n'
        f"tags:\n"
        f"  - granola\n"
        f"  - meeting\n"
        f"generated-by: AI\n"
        f"---\n\n"
        f"# {title}\n\n"
        f"## Summary\n\n"
        f"{summary_md or '*(No summary provided)*'}\n\n"
        f"> [!abstract]- Full Transcript\n"
        f"{callout_body}\n"
    )
    filename = f"{date_prefix}-{slugify_title(title)}.md"
    return filename, markdown


def granola_note_id(text: str) -> str:
    if not text.startswith("---\n") or "\n---" not in text[4:]:
        return ""
    try:
        frontmatter = yaml.safe_load(text[4:].split("\n---", 1)[0])
    except yaml.YAMLError:
        logger.warning("Skipping a Granola note with invalid frontmatter")
        return ""
    return str(frontmatter.get("granola_id", "")) if isinstance(frontmatter, dict) else ""


def process_granola_event(
    note_id: str,
    config: Config,
    granola_client: GranolaClient,
    *,
    store: ConversationStore | None = None,
    existing_path: str | None = None,
) -> str:
    note = granola_client.fetch_note_with_transcript(note_id)
    filename, markdown = render_granola_markdown(note)
    rel_save_path = normalize_rel_path(f"{config.granola.save_folder}/{filename}")
    previous = store.granola_file_state(note_id) if store else None
    if previous:
        rel_save_path = previous[0]
    elif existing_path:
        rel_save_path = existing_path
    full_target = (config.vault.path / rel_save_path).resolve()
    if full_target.exists() and granola_note_id(full_target.read_text(encoding="utf-8")) != note_id:
        if store and (previous or existing_path):
            current_hash = hashlib.sha256(full_target.read_bytes()).hexdigest()
            raise GranolaConflict("Existing meeting note requires review", rel_save_path, current_hash)
        stem = filename.removesuffix(".md")
        rel_save_path = normalize_rel_path(f"{config.granola.save_folder}/{stem}-{note_id[-4:]}.md")
    sandbox = VaultSandbox(
        config.vault,
        ChannelConfig(name="granola", title="Granola"),
    )
    if store:
        target = sandbox.resolve_path(rel_save_path, for_write=True)
        if target.exists():
            existing = target.read_text(encoding="utf-8")
            # Granola sometimes returns no folder membership for notes which have a
            # known local label. Preserve that label rather than erase it or report
            # a conflict caused solely by the incomplete metadata.
            if not note.get("folder_membership") and granola_note_id(existing) == note_id:
                header_end = existing.find("\n---", 4)
                for line in existing[4:header_end].splitlines():
                    if line.startswith("granola_folder:"):
                        try:
                            folder = yaml.safe_load(line)
                        except yaml.YAMLError:
                            break
                        if (
                            isinstance(folder, dict)
                            and isinstance(folder.get("granola_folder"), str)
                            and folder["granola_folder"]
                        ):
                            markdown = re.sub(
                                r"(?m)^granola_folder:.*$", lambda _, value=line: value, markdown, count=1
                            )
                        break
            previous_hash = previous[1] if previous and previous[0] == rel_save_path else None
            current_hash = hashlib.sha256(existing.encode("utf-8")).hexdigest()
            if existing != markdown and current_hash != previous_hash:
                raise GranolaConflict("Existing meeting note requires review", rel_save_path, current_hash)
        saved = sandbox.write_file(rel_save_path, markdown)
        store.save_granola_file_state(note_id, saved, hashlib.sha256(markdown.encode("utf-8")).hexdigest())
        return saved
    return sandbox.write_file(rel_save_path, markdown)


def index_granola_notes(config: Config) -> tuple[dict[str, str], set[str]]:
    """Find existing notes by ID so renamed notes are not duplicated."""
    sandbox = VaultSandbox(config.vault, ChannelConfig(name="granola", title="Granola"))
    folder = sandbox.resolve_path(config.granola.save_folder, for_write=True)
    index: dict[str, str] = {}
    duplicates: set[str] = set()
    if not folder.exists():
        return index, duplicates
    for path in folder.rglob("*.md"):
        if path.is_symlink() or not path.resolve().is_relative_to(sandbox.root):
            continue
        note_id = granola_note_id(path.read_text(encoding="utf-8"))
        if note_id in index:
            duplicates.add(note_id)
        elif note_id:
            index[note_id] = path.relative_to(sandbox.root).as_posix()
    return index, duplicates


def sync_recent_granola_notes(
    config: Config,
    store: ConversationStore,
    granola_client: GranolaClient,
    limit: int | None = None,
) -> list[str]:
    folder_ids = config.granola.allowed_folder_ids or [None]
    synced: list[str] = []
    conflicts = 0
    existing_notes, duplicate_ids = index_granola_notes(config)
    known_conflicts = {item["event_id"]: item for item in store.granola_conflicts()}
    for fid in folder_ids:
        for item in granola_client.list_notes(limit=limit, folder_id=fid):
            nid = str(item.get("id", ""))
            if not nid:
                continue
            updated_at = str(item.get("updated_at") or item.get("created_at") or "")
            event_key = f"poll:{nid}:{updated_at}"
            if store.event_is_claimed(event_key):
                continue
            if nid in duplicate_ids:
                conflicts += 1
                logger.warning("Skipping a Granola item with multiple existing notes")
                continue
            conflict = known_conflicts.get(event_key)
            if conflict:
                target = VaultSandbox(config.vault, ChannelConfig(name="granola", title="Granola")).resolve_path(
                    conflict["rel_path"], for_write=True
                )
                if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == conflict["content_hash"]:
                    conflicts += 1
                    continue
                store.clear_granola_conflict(event_key)
            try:
                saved = process_granola_event(
                    nid, config, granola_client, store=store, existing_path=existing_notes.get(nid)
                )
            except GranolaConflict as exc:
                conflicts += 1
                store.save_granola_conflict(event_key, nid, exc.rel_path, exc.content_hash)
                continue
            store.claim_webhook_event(event_key, "note.polled", nid)
            store.clear_granola_conflict(event_key)
            synced.append(saved)
    if conflicts:
        raise GranolaConflict(f"{conflicts} meeting notes require review")
    return synced


async def granola_poll_loop(
    config: Config,
    store: ConversationStore,
    granola_client: GranolaClient,
    interval_seconds: float | None = None,
) -> None:
    if interval_seconds is None:
        interval_seconds = config.granola.poll_interval_minutes * 60
    if interval_seconds <= 0:
        return
    while True:
        delay = interval_seconds
        if granola_client.api_key:
            store.poll_started("granola")
            try:
                synced = await asyncio.to_thread(sync_recent_granola_notes, config, store, granola_client)
            except GranolaBackoff as exc:
                store.poll_failed("granola", "GranolaBackoff")
                delay = max(interval_seconds, exc.seconds)
                logger.warning("Granola poll deferred; will retry")
            except Exception as exc:
                store.poll_failed("granola", type(exc).__name__)
                logger.warning("Granola poll failed (%s); will retry", type(exc).__name__)
            else:
                store.poll_succeeded("granola", len(synced))
        await asyncio.sleep(delay)
