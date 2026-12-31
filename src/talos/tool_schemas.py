"""Tool definitions shared by all agent backends."""

from typing import Any

__all__ = ["HEALTH_TOOLS", "IMPROVEMENTS_TOOLS", "OPENAI_TOOLS", "ZOTERO_TOOLS", "mcp_tools"]

HEALTH_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "health_overview",
            "description": "Get the current read-only summary of recorded health data.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
]

IMPROVEMENTS_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_recent_traces",
            "description": "List recent read-only agent execution traces across channels.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string"},
                    "status": {"type": "string"},
                    "since_hours": {"type": "number"},
                    "limit": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_trace_detail",
            "description": "Inspect the complete timeline (events, model calls, tool logs) for a trace.",
            "parameters": {
                "type": "object",
                "properties": {"trace_id": {"type": "string"}},
                "required": ["trace_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_channel_messages",
            "description": "Read recent conversation messages from another channel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["channel"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_improvement_bundle",
            "description": "Save a structured Markdown handoff bundle with correlated traces into Improvements/ in the vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "feedback": {"type": "string"},
                    "target_channel": {"type": "string"},
                    "notes": {"type": "string"},
                    "trace_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["title", "feedback"],
                "additionalProperties": False,
            },
        },
    },
]

ZOTERO_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "find_zotero_pdf",
            "parameters": {
                "type": "object",
                "properties": {"item_key": {"type": "string"}},
                "required": ["item_key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "download_paper_pdf",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zotero_search",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zotero_add_paper",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "authors": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "date": {"type": "string"},
                    "url": {"type": "string"},
                    "doi": {"type": "string"},
                    "abstract": {"type": "string"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zotero_save_note",
            "parameters": {
                "type": "object",
                "properties": {
                    "item_key": {"type": "string"},
                    "note_markdown": {
                        "type": "string",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["item_key", "note_markdown"],
            },
        },
    },
]

OPENAI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "parameters": {
                "type": "object",
                "properties": {
                    "subpath": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_vault",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_history",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string"},
                    "start_line": {"type": "integer", "description": "Optional 1-based start line."},
                    "end_line": {"type": "integer", "description": "Optional 1-based inclusive end line."},
                },
                "required": ["rel_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["rel_path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["rel_path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_file",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["rel_path", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_file",
            "parameters": {
                "type": "object",
                "properties": {
                    "src_rel_path": {"type": "string"},
                    "dst_rel_path": {"type": "string"},
                },
                "required": ["src_rel_path", "dst_rel_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                },
                "required": ["url"],
            },
        },
    },
]


def mcp_tools(tools: list[dict[str, Any]], *, exclude: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Translate channel tool definitions into the MCP tool-list format."""
    result = []
    for tool in tools:
        function = tool["function"]
        if function["name"] in exclude:
            continue
        spec = {"name": function["name"], "inputSchema": function["parameters"]}
        if function.get("description"):
            spec["description"] = function["description"]
        result.append(spec)
    return result
