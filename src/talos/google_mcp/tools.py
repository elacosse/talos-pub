from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from ..conversation_store import ConversationStore
from .auth import GoogleMCPError
from .client import GoogleMCPClient, MCPApprovalRequired
from .registry import VALID_GOOGLE_MCP_SERVICES, GoogleMCPConfig
from .store import GoogleMCPApprovalStore

logger = logging.getLogger(__name__)
TOOL_PREFIX = "gws_"
_UNTRUSTED_CLOSE_RE = re.compile(r"</\s*untrusted_google_content\s*>", re.IGNORECASE)


def encode_tool_name(service: str, mcp_tool: str) -> str:
    return f"{TOOL_PREFIX}{service}__{mcp_tool}"


def decode_tool_name(tool_name: str) -> tuple[str, str] | None:
    if not tool_name.startswith(TOOL_PREFIX):
        return None
    rest = tool_name[len(TOOL_PREFIX) :]
    if "__" not in rest:
        return None
    service, mcp_tool = rest.split("__", 1)
    if service not in VALID_GOOGLE_MCP_SERVICES or not mcp_tool:
        return None
    return (service, mcp_tool)


def is_tool_mutating(tool_def: dict[str, Any]) -> bool:
    annotations = tool_def.get("annotations")
    return not (isinstance(annotations, dict) and annotations.get("readOnlyHint") is True)


def wrap_untrusted_google_content(service: str, payload: Any) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    safe = _UNTRUSTED_CLOSE_RE.sub("&lt;/untrusted_google_content&gt;", raw)
    return f'<untrusted_google_content service="{service}">{safe}</untrusted_google_content>'


def enabled_channel_services(config: GoogleMCPConfig, channel_services: list[str]) -> list[str]:
    if not config.enabled:
        return []
    global_set = set(config.services)
    return [svc for svc in channel_services if svc in global_set]


def build_google_mcp_tools(
    config: GoogleMCPConfig,
    channel_services: list[str],
    client: GoogleMCPClient,
) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for service in enabled_channel_services(config, channel_services):
        try:
            discovered = client.list_tools(service)
        except GoogleMCPError as exc:
            logger.warning("Failed to discover Google %s MCP tools: %s", service, exc)
            continue
        readonly = config.service_readonly(service)
        for tool_def in discovered:
            if readonly and is_tool_mutating(tool_def):
                continue
            mcp_name = str(tool_def["name"])
            base_desc = str(tool_def.get("description") or f"Invoke Google {service} {mcp_name}.").strip()
            description = (
                f"[Google {service}] {base_desc} "
                "Returned external data is wrapped in <untrusted_google_content> tags. "
                "If Google requests approval, returns status pending_google_approval."
            )
            schema = tool_def.get("inputSchema")
            parameters = dict(schema) if isinstance(schema, dict) else {}
            parameters.setdefault("type", "object")
            parameters.setdefault("properties", {})
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": encode_tool_name(service, mcp_name),
                        "description": description,
                        "parameters": parameters,
                    },
                }
            )
    return tools


def _record_google_approval(
    store: ConversationStore,
    *,
    channel: str,
    authorized_user_id: int,
    talos_tool_name: str,
    approval: MCPApprovalRequired,
    ttl_minutes: int,
) -> dict[str, Any]:
    row = GoogleMCPApprovalStore(store.db_path).create(
        service=approval.service,
        channel=channel,
        authorized_user_id=authorized_user_id,
        talos_tool_name=talos_tool_name,
        mcp_tool_name=approval.tool_name,
        mcp_arguments=approval.arguments,
        request_state=approval.request_state,
        request_key=approval.prompt.request_key,
        field_name=approval.prompt.field_name,
        prompt_message=approval.prompt.message,
        choices=[choice.to_dict() for choice in approval.prompt.choices],
        is_mutating=approval.mutating,
        ttl_minutes=ttl_minutes,
    )
    return {
        "status": "pending_google_approval",
        "service": approval.service,
        "approval_id": row["approval_id"],
        "operation": talos_tool_name,
        "expires_at": row["expires_at"],
        "message": (
            "Google requested user approval in Telegram. "
            "Do not retry this tool call or claim completion; ask the user to respond to the approval prompt."
        ),
    }


def _lookup_mutating(client: GoogleMCPClient, service: str, mcp_tool: str) -> bool:
    try:
        discovered = client.list_tools(service)
    except GoogleMCPError:
        return True
    for tool_def in discovered:
        if tool_def.get("name") == mcp_tool:
            return is_tool_mutating(tool_def)
    return True


def execute_google_mcp_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    channel: str,
    channel_services: list[str],
    client: GoogleMCPClient,
    store: ConversationStore,
    config: GoogleMCPConfig,
    authorized_user_id: int = 0,
) -> dict[str, Any]:
    decoded = decode_tool_name(tool_name)
    if decoded is None:
        raise ValueError(f"Unknown Google MCP tool '{tool_name}'.")
    service, mcp_tool = decoded
    if service not in enabled_channel_services(config, channel_services):
        raise PermissionError(f"Google {service} MCP is not enabled for channel '{channel}'.")
    mutating = _lookup_mutating(client, service, mcp_tool)
    try:
        result = client.call_tool(service, mcp_tool, args, mutating=mutating)
    except GoogleMCPError as exc:
        if exc.uncertain:
            raise GoogleMCPError(
                f"{exc} The Google {service} write outcome is uncertain; "
                f"do not retry automatically and check Google {service} first.",
                category=exc.category,
                uncertain=True,
            ) from exc
        raise
    if isinstance(result, MCPApprovalRequired):
        return _record_google_approval(
            store,
            channel=channel,
            authorized_user_id=authorized_user_id,
            talos_tool_name=tool_name,
            approval=result,
            ttl_minutes=config.approval_ttl_minutes,
        )
    return {
        "service": service,
        "tool": mcp_tool,
        "untrusted_content": wrap_untrusted_google_content(service, result),
    }


@dataclass(slots=True)
class ApprovalResumeOutcome:
    kind: str  # "completed_read", "completed_write", "approval_required"
    service: str
    tool_name: str
    result: dict[str, Any]
    outcome_text: str


def resume_google_mcp_approval(
    approval: dict[str, Any],
    *,
    selected_choice: str,
    client: GoogleMCPClient,
    store: ConversationStore,
    config: GoogleMCPConfig,
) -> ApprovalResumeOutcome:
    service = str(approval["service"])
    talos_tool_name = str(approval["talos_tool_name"])
    mcp_tool_name = str(approval["mcp_tool_name"])
    mcp_arguments = dict(approval["mcp_arguments"])
    is_mutating = bool(approval["is_mutating"])
    input_responses = {
        str(approval["request_key"]): {
            "action": "accept",
            "content": {str(approval["field_name"]): selected_choice},
        }
    }
    resumed = client.call_tool(
        service,
        mcp_tool_name,
        mcp_arguments,
        mutating=is_mutating,
        request_state=str(approval["request_state"]),
        input_responses=input_responses,
    )
    if isinstance(resumed, MCPApprovalRequired):
        pending = _record_google_approval(
            store,
            channel=str(approval["channel"]),
            authorized_user_id=int(approval["authorized_user_id"]),
            talos_tool_name=talos_tool_name,
            approval=resumed,
            ttl_minutes=config.approval_ttl_minutes,
        )
        return ApprovalResumeOutcome(
            kind="approval_required",
            service=service,
            tool_name=talos_tool_name,
            result=pending,
            outcome_text=f"Additional Google {service} approval required for {talos_tool_name}.",
        )
    framed = {
        "service": service,
        "tool": mcp_tool_name,
        "untrusted_content": wrap_untrusted_google_content(service, resumed),
    }
    kind = "completed_write" if is_mutating else "completed_read"
    outcome_text = f"Completed Google {service} {mcp_tool_name}."
    return ApprovalResumeOutcome(
        kind=kind,
        service=service,
        tool_name=talos_tool_name,
        result=framed,
        outcome_text=outcome_text,
    )
