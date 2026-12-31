"""Dispatch channel tools, enforce availability, and record results."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .conversation_store import ConversationStore
from .google_mcp.client import GoogleMCPClient
from .google_mcp.registry import GoogleMCPConfig
from .google_mcp.tools import decode_tool_name, execute_google_mcp_tool
from .improvements import (
    IMPROVEMENTS_CHANNEL,
    get_channel_messages,
    get_trace_detail,
    list_recent_traces,
    save_improvement_bundle,
)
from .memory.config import MemoryConfig
from .memory.store import MemoryStore
from .memory.tools import MEMORY_TOOL_NAMES, execute_memory_tool
from .papers.download import acquire_pdf
from .papers.zotero import ZoteroClient, find_zotero_pdf
from .vault import VaultSandbox


def _string_list(value: Any) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def execute_tool(
    sandbox: VaultSandbox,
    store: ConversationStore,
    tool_name: str,
    args: dict[str, Any],
    zotero_client: ZoteroClient | None = None,
    status_out: list[bool] | None = None,
    timezone_name: str | None = None,
    memory_cfg: MemoryConfig | None = None,
    google_mcp_cfg: GoogleMCPConfig | None = None,
    google_mcp_client: GoogleMCPClient | None = None,
    authorized_user_id: int = 0,
) -> str:
    started = time.monotonic()
    failed = False
    try:
        if tool_name == "health_overview":
            if sandbox.channel.name != "health-food-sport":
                raise PermissionError("Health overview is not enabled for this channel.")
            from .health.overview import health_overview

            try:
                name = timezone_name or os.environ.get("TZ")
                zone = ZoneInfo(name) if name else datetime.now().astimezone().tzinfo
            except ZoneInfoNotFoundError:
                zone = datetime.now().astimezone().tzinfo
            if zone is None:
                raise ValueError("Local timezone is unavailable")
            result = health_overview(store.db_path, zone)
        elif tool_name == "list_files":
            result: Any = sandbox.list_files(subpath=str(args.get("subpath", "")))
        elif tool_name == "search_vault":
            result = sandbox.search_vault(query=str(args["query"]))
        elif tool_name == "search_history":
            result = store.search_history(sandbox.channel.name, query=str(args["query"]))
        elif tool_name in MEMORY_TOOL_NAMES:
            active_mem = memory_cfg or MemoryConfig()
            if not active_mem.live_tools_active:
                raise PermissionError("Memory tools are not enabled.")
            result = execute_memory_tool(
                MemoryStore(sandbox.root, active_mem.storage.dir, db_path=store.db_path),
                active_mem.policy_for(sandbox.channel.name),
                sandbox.channel.name,
                tool_name,
                args,
            )
        elif decode_tool_name(tool_name) is not None:
            active_gmcp = google_mcp_cfg or GoogleMCPConfig()
            gmcp_client = google_mcp_client or GoogleMCPClient(active_gmcp)
            result = execute_google_mcp_tool(
                tool_name,
                args,
                channel=sandbox.channel.name,
                channel_services=sandbox.channel.google_mcp,
                client=gmcp_client,
                store=store,
                config=active_gmcp,
                authorized_user_id=authorized_user_id,
            )
        elif tool_name == "read_file":
            try:
                start_line = args.get("start_line")
                end_line = args.get("end_line")
                result = sandbox.read_file(
                    rel_path=str(args["rel_path"]),
                    start_line=int(start_line) if start_line is not None else None,
                    end_line=int(end_line) if end_line is not None else None,
                )
            except FileNotFoundError as exc:
                result = str(exc)
        elif tool_name == "write_file":
            saved = sandbox.write_file(rel_path=str(args["rel_path"]), content=str(args["content"]))
            result = f"Wrote '{saved}'."
        elif tool_name == "edit_file":
            saved = sandbox.edit_file(
                rel_path=str(args["rel_path"]),
                old_text=str(args["old_text"]),
                new_text=str(args["new_text"]),
            )
            result = f"Edited '{saved}'."
        elif tool_name == "append_file":
            saved = sandbox.append_file(rel_path=str(args["rel_path"]), text=str(args["text"]))
            result = f"Appended to '{saved}'."
        elif tool_name == "move_file":
            moved = sandbox.move_file(
                src_rel_path=str(args["src_rel_path"]),
                dst_rel_path=str(args["dst_rel_path"]),
            )
            result = f"Moved to '{moved}'."
        elif tool_name == "fetch_url":
            result = sandbox.fetch_url(url=str(args["url"]))
        elif tool_name in ("download_paper_pdf", "find_zotero_pdf"):
            if not sandbox.channel.zotero_group_id:
                raise PermissionError("PDF paper reading is not enabled for this channel.")
            if tool_name == "download_paper_pdf":
                result = {"path": acquire_pdf(sandbox, str(args["url"]))}
            else:
                zclient = zotero_client or ZoteroClient(group_id=sandbox.channel.zotero_group_id)
                result = {"path": find_zotero_pdf(sandbox, zclient, str(args["item_key"]))}
        elif tool_name in ("zotero_search", "zotero_add_paper", "zotero_save_note"):
            if not sandbox.channel.zotero_group_id:
                raise PermissionError(f"Zotero is not enabled for channel '{sandbox.channel.name}'.")
            zclient = zotero_client or ZoteroClient(group_id=sandbox.channel.zotero_group_id)
            if tool_name == "zotero_search":
                result = zclient.search_items(query=str(args["query"]))
            elif tool_name == "zotero_add_paper":
                authors = _string_list(args.get("authors"))
                tags = _string_list(args.get("tags"))
                result = zclient.add_paper(
                    title=str(args["title"]),
                    authors=authors,
                    date_str=str(args.get("date", "")),
                    url=str(args.get("url", "")),
                    doi=str(args.get("doi", "")),
                    abstract=str(args.get("abstract", "")),
                    tags=tags,
                )
            else:
                tags = _string_list(args.get("tags"))
                result = zclient.save_note(
                    item_key=str(args["item_key"]),
                    note_markdown=str(args["note_markdown"]),
                    tags=tags,
                )
        elif tool_name in (
            "list_recent_traces",
            "get_trace_detail",
            "get_channel_messages",
            "save_improvement_bundle",
        ):
            if sandbox.channel.name != IMPROVEMENTS_CHANNEL:
                raise PermissionError(f"Improvements tool '{tool_name}' is not enabled for this channel.")
            if tool_name == "list_recent_traces":
                result = list_recent_traces(
                    store,
                    channel=str(args["channel"]) if args.get("channel") is not None else None,
                    status=str(args["status"]) if args.get("status") is not None else None,
                    since_hours=args.get("since_hours"),
                    limit=args.get("limit"),
                )
            elif tool_name == "get_trace_detail":
                result = get_trace_detail(store, trace_id=str(args["trace_id"]))
            elif tool_name == "get_channel_messages":
                result = get_channel_messages(
                    store,
                    channel=str(args["channel"]),
                    limit=args.get("limit"),
                )
            else:
                result = save_improvement_bundle(
                    sandbox,
                    store,
                    title=str(args["title"]),
                    feedback=str(args["feedback"]),
                    target_channel=str(args.get("target_channel", "")),
                    notes=str(args.get("notes", "")),
                    trace_ids=_string_list(args.get("trace_ids")),
                )
        else:
            failed = True
            result = f"Error: Unknown tool '{tool_name}'."
    except Exception as exc:
        failed = True
        result = f"Error: {exc}"

    serialized = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    if status_out is not None:
        status_out.append(failed)
    store.log_tool_call(
        sandbox.channel.name,
        tool_name,
        json.dumps(args, ensure_ascii=False),
        serialized,
        is_error=failed,
        duration_ms=(time.monotonic() - started) * 1000.0,
    )
    return serialized
