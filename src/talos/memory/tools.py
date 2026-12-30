"""Scoped memory tool schemas and execution dispatcher."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .config import ChannelMemoryPolicy
from .store import MemoryStore

MEMORY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "memory_list",
            "description": "List the index status and topic note filenames in global or channel memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                },
                "required": ["scope"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_read",
            "description": "Read the index ('index') or a linked topic note ('<topic>.md') from global or channel memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                    "name": {"type": "string"},
                },
                "required": ["scope"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_append",
            "description": "Append a date-stamped memory entry to the index or a linked topic note.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                    "entry": {"type": "string"},
                    "name": {"type": "string"},
                },
                "required": ["scope", "entry"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_edit",
            "description": "Replace an exact text snippet inside a memory index or topic note.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "name": {"type": "string"},
                },
                "required": ["scope", "old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_write",
            "description": "Create or replace a linked topic note (or initialize an empty index).",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                    "content": {"type": "string"},
                    "name": {"type": "string"},
                },
                "required": ["scope", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_delete",
            "description": "Delete a linked topic note from global or channel memory (cannot delete 'index').",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["global", "channel"]},
                    "name": {"type": "string"},
                },
                "required": ["scope", "name"],
                "additionalProperties": False,
            },
        },
    },
]

MEMORY_TOOL_NAMES: frozenset[str] = frozenset(tool["function"]["name"] for tool in MEMORY_TOOLS)
_WRITE_TOOL_NAMES: frozenset[str] = frozenset({"memory_append", "memory_edit", "memory_write", "memory_delete"})


def active_memory_tools(policy: ChannelMemoryPolicy) -> list[dict[str, Any]]:
    can_write = policy.write_channel or policy.write_global
    tools = [tool for tool in MEMORY_TOOLS if can_write or tool["function"]["name"] not in _WRITE_TOOL_NAMES]
    return copy.deepcopy(tools)


def _check_permission(policy: ChannelMemoryPolicy, scope: str, *, for_write: bool) -> None:
    if scope == "global":
        if for_write and not policy.write_global:
            raise PermissionError("This channel is not permitted to write global memory.")
        if not for_write and not policy.read_global:
            raise PermissionError("This channel is not permitted to read global memory.")
    elif scope == "channel":
        if for_write and not policy.write_channel:
            raise PermissionError("This channel is not permitted to write channel memory.")
    else:
        raise ValueError("Memory scope must be 'global' or 'channel'.")


def _require_str_arg(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{key}' must be a string.")
    return value


def execute_memory_tool(
    store: MemoryStore,
    policy: ChannelMemoryPolicy,
    channel_name: str | None,
    tool_name: str,
    args: dict[str, Any],
    *,
    allow_overwrite_index: bool = False,
    overlay: dict[Path, str | None] | None = None,
) -> Any:
    raw_scope = args.get("scope")
    scope = raw_scope.strip() if isinstance(raw_scope, str) else ""
    is_write = tool_name in _WRITE_TOOL_NAMES
    _check_permission(policy, scope, for_write=is_write)
    target_channel = channel_name if scope == "channel" else None

    raw_name = args.get("name")
    if raw_name is None:
        note_name = "index"
    elif isinstance(raw_name, str):
        note_name = raw_name or "index"
    else:
        raise ValueError("Parameter 'name' must be a string.")

    if tool_name == "memory_list":
        return store.list_notes(scope, target_channel, overlay=overlay)
    if tool_name == "memory_read":
        return store.read(scope, target_channel, note_name, overlay=overlay)
    if tool_name == "memory_append":
        updated = store.append(scope, _require_str_arg(args, "entry"), target_channel, note_name, overlay=overlay)
        return f"Appended to {scope} memory ({updated})"
    if tool_name == "memory_edit":
        updated = store.edit(
            scope,
            _require_str_arg(args, "old_text"),
            _require_str_arg(args, "new_text"),
            target_channel,
            note_name,
            overlay=overlay,
        )
        return f"Edited {scope} memory ({updated})"
    if tool_name == "memory_write":
        updated = store.write(
            scope,
            _require_str_arg(args, "content"),
            target_channel,
            note_name,
            allow_overwrite_index=allow_overwrite_index,
            overlay=overlay,
        )
        return f"Wrote {scope} memory ({updated})"
    if tool_name == "memory_delete":
        deleted = store.delete(scope, _require_str_arg(args, "name"), target_channel, overlay=overlay)
        return f"Deleted {scope} memory topic ({deleted})"
    raise ValueError(f"Unknown memory tool: {tool_name}")
