from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .auth import GoogleMCPError, GoogleOAuthTokenStore, scrub_secrets
from .registry import GoogleMCPConfig

MCP_PROTOCOL_VERSION = "2026-07-28"
MCP_LIST_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_TOOLS_CACHE_TTL_SECONDS = 3600.0
_MAX_TOOL_LIST_PAGES = 20
_AUTH_ERROR_MARKERS = ("token", "auth", "unauthorized", "invalid_grant", "credential", "expired", "unauthenticated")


@dataclass(slots=True)
class ApprovalChoice:
    value: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"value": self.value, "label": self.label}


@dataclass(slots=True)
class ApprovalPrompt:
    request_key: str
    field_name: str
    message: str
    choices: list[ApprovalChoice]


@dataclass(slots=True)
class MCPApprovalRequired:
    service: str
    tool_name: str
    arguments: dict[str, Any]
    request_state: str
    prompt: ApprovalPrompt
    mutating: bool


def _extract_tool_payload(result: dict[str, Any]) -> Any:
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    content = result.get("content")
    if isinstance(content, list):
        texts = [str(item["text"]) for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)]
        if not texts:
            return {}
        combined = "\n".join(texts).strip()
        try:
            return json.loads(combined)
        except json.JSONDecodeError:
            return {"text": combined}
    return result


def _parse_approval_required(
    service: str,
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    *,
    mutating: bool,
) -> MCPApprovalRequired:
    request_state = result.get("requestState")
    input_requests = result.get("inputRequests")
    if not isinstance(request_state, str) or not request_state.strip() or not isinstance(input_requests, dict):
        raise GoogleMCPError(
            "Google requested approval with an unsupported or incomplete payload.",
            category="unsupported_approval",
        )
    if len(input_requests) != 1:
        raise GoogleMCPError(
            "Google requested multiple or empty approval inputs, which cannot be safely presented in Telegram.",
            category="unsupported_approval",
        )
    request_key, req_body = next(iter(input_requests.items()))
    if not isinstance(req_body, dict) or req_body.get("method") != "elicitation/create":
        raise GoogleMCPError(
            "Google requested an unsupported elicitation method.",
            category="unsupported_approval",
        )
    params = req_body.get("params")
    if not isinstance(params, dict) or params.get("mode") != "form":
        raise GoogleMCPError(
            "Google requested a non-form elicitation mode that cannot be safely presented in Telegram.",
            category="unsupported_approval",
        )
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or len(properties) != 1:
        raise GoogleMCPError(
            "Google approval form schema is unsupported and cannot be safely presented in Telegram.",
            category="unsupported_approval",
        )
    field_name, field_schema = next(iter(properties.items()))
    if not isinstance(field_schema, dict):
        raise GoogleMCPError(
            "Google approval form field schema is invalid.",
            category="unsupported_approval",
        )

    choices: list[ApprovalChoice] = []
    enum_vals = field_schema.get("enum")
    one_of = field_schema.get("oneOf")
    if isinstance(enum_vals, list) and enum_vals and all(isinstance(v, str) and v for v in enum_vals):
        str_vals = [str(v) for v in enum_vals]
        enum_names = field_schema.get("enumNames")
        str_names: list[str] | None = (
            [str(n).strip() for n in enum_names]
            if isinstance(enum_names, list)
            and len(enum_names) == len(str_vals)
            and all(isinstance(n, str) and n.strip() for n in enum_names)
            else None
        )
        for idx, val in enumerate(str_vals):
            label = str_names[idx] if str_names is not None else val
            choices.append(ApprovalChoice(value=val, label=label))
    elif isinstance(one_of, list) and one_of:
        for option in one_of:
            if not isinstance(option, dict):
                choices = []
                break
            const_val = option.get("const")
            if not isinstance(const_val, str) or not const_val:
                choices = []
                break
            title_val = option.get("title")
            label = str(title_val).strip() if isinstance(title_val, str) and title_val.strip() else const_val
            choices.append(ApprovalChoice(value=const_val, label=label))

    if not choices:
        raise GoogleMCPError(
            "Google approval form requires free-text or unsupported input choices.",
            category="unsupported_approval",
        )

    message = str(params.get("message") or f"Google requests approval for {service}:{tool_name}.").strip()
    return MCPApprovalRequired(
        service=service,
        tool_name=tool_name,
        arguments=dict(arguments),
        request_state=request_state,
        prompt=ApprovalPrompt(
            request_key=str(request_key),
            field_name=str(field_name),
            message=message,
            choices=choices,
        ),
        mutating=mutating,
    )


def _parse_mcp_http_response(response: httpx.Response, service: str) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        last_payload: dict[str, Any] | None = None
        for line in response.text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            data_str = stripped[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                parsed = json.loads(data_str)
            except json.JSONDecodeError as exc:
                raise GoogleMCPError(f"Google {service} MCP returned invalid SSE JSON.", category="protocol") from exc
            if isinstance(parsed, dict):
                last_payload = parsed
        if last_payload is None:
            raise GoogleMCPError(f"Google {service} MCP returned an empty event stream.", category="protocol")
        return last_payload

    try:
        payload = response.json()
    except ValueError as exc:
        raise GoogleMCPError(f"Google {service} MCP returned invalid JSON.", category="protocol") from exc
    if not isinstance(payload, dict):
        raise GoogleMCPError(f"Google {service} MCP returned a non-object JSON-RPC response.", category="protocol")
    return payload


class GoogleMCPClient:
    """Host-side JSON-RPC 2.0 client for Google Workspace MCP servers."""

    def __init__(
        self,
        config: GoogleMCPConfig,
        *,
        token_store: GoogleOAuthTokenStore | None = None,
        http_client: httpx.Client | None = None,
        tools_cache_ttl_seconds: float = DEFAULT_TOOLS_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._http_client = http_client
        self._token_store = token_store or GoogleOAuthTokenStore(
            config.credentials_dir,
            scopes=config.enabled_scopes(),
            timeout_seconds=config.timeout_seconds,
            http_client=http_client,
        )
        self._rpc_id = 0
        self._lock = threading.Lock()
        self._tools_cache_ttl = tools_cache_ttl_seconds
        self._clock = clock
        self._tools_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _next_id(self) -> int:
        with self._lock:
            self._rpc_id += 1
            return self._rpc_id

    def _send_jsonrpc(
        self,
        service: str,
        payload: dict[str, Any],
        *,
        mutating: bool,
        protocol_version: str = MCP_PROTOCOL_VERSION,
        extra_secrets: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        mcp_url = self.config.service_url(service)
        method = str(payload.get("method", "tools/call"))
        params = payload.get("params")
        tool_name = str(params["name"]) if isinstance(params, dict) and "name" in params else None
        client = self._http_client or httpx.Client(timeout=self.config.timeout_seconds)
        close_after = self._http_client is None
        try:
            attempt = 0
            while True:
                token = self._token_store.get_access_token(force_refresh=(attempt == 1))
                secrets = self._token_store.known_secrets() + extra_secrets + (token,)
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": protocol_version,
                    "Mcp-Method": method,
                }
                if tool_name is not None:
                    headers["Mcp-Name"] = tool_name
                try:
                    response = client.post(
                        mcp_url,
                        json=payload,
                        headers=headers,
                        timeout=self.config.timeout_seconds,
                    )
                except httpx.TimeoutException as exc:
                    raise GoogleMCPError(
                        f"Google {service} MCP request timed out after {self.config.timeout_seconds}s.",
                        category="timeout",
                        uncertain=mutating,
                    ) from exc
                except httpx.HTTPError as exc:
                    detail = scrub_secrets(str(exc), secrets)
                    raise GoogleMCPError(
                        f"Google {service} MCP transport error: {detail}",
                        category="transport",
                        uncertain=mutating,
                    ) from exc

                if response.status_code == 401 and attempt == 0:
                    attempt = 1
                    continue
                if response.status_code in (401, 403):
                    detail = scrub_secrets(response.text.strip() or f"HTTP {response.status_code}", secrets)
                    raise GoogleMCPError(
                        f"Google {service} authentication error ({response.status_code}): {detail}. "
                        "Re-authorize with `talos google-mcp auth`.",
                        category="auth",
                    )
                if response.status_code >= 400:
                    detail = scrub_secrets(response.text.strip() or f"HTTP {response.status_code}", secrets)
                    raise GoogleMCPError(
                        f"Google {service} MCP HTTP error ({response.status_code}): {detail}",
                        category="upstream",
                    )
                return _parse_mcp_http_response(response, service)
        finally:
            if close_after:
                client.close()

    def _unwrap_result(
        self,
        service: str,
        envelope: dict[str, Any],
        extra_secrets: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        secrets = self._token_store.known_secrets() + extra_secrets
        if "error" in envelope:
            err = envelope["error"]
            raw_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            detail = scrub_secrets(str(raw_msg), secrets)
            category = "auth" if any(marker in detail.lower() for marker in _AUTH_ERROR_MARKERS) else "upstream"
            raise GoogleMCPError(f"Google {service} MCP error: {detail}", category=category)
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise GoogleMCPError(f"Google {service} MCP returned an invalid result payload.", category="protocol")
        return result

    def list_tools(self, service: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = self._clock()
        if not force_refresh:
            with self._lock:
                cached = self._tools_cache.get(service)
            if cached is not None and now < cached[0]:
                return list(cached[1])
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_TOOL_LIST_PAGES):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            envelope = self._send_jsonrpc(
                service,
                {"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/list", "params": params},
                mutating=False,
                protocol_version=MCP_LIST_PROTOCOL_VERSION,
            )
            result = self._unwrap_result(service, envelope)
            raw_tools = result.get("tools")
            if not isinstance(raw_tools, list):
                raise GoogleMCPError(f"Google {service} MCP tools/list omitted tools list.", category="protocol")
            tools.extend(item for item in raw_tools if isinstance(item, dict) and isinstance(item.get("name"), str))
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise GoogleMCPError(
                    f"Google {service} MCP tools/list returned a repeated cursor.", category="protocol"
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise GoogleMCPError(f"Google {service} MCP tools/list exceeded pagination limit.", category="protocol")
        with self._lock:
            self._tools_cache[service] = (self._clock() + self._tools_cache_ttl, tools)
        return list(tools)

    def call_tool(
        self,
        service: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        mutating: bool = False,
        request_state: str | None = None,
        input_responses: dict[str, Any] | None = None,
    ) -> Any:
        if mutating and self.config.service_readonly(service):
            raise GoogleMCPError(
                f"Google {service} MCP is configured in read-only mode.",
                category="readonly",
            )
        params: dict[str, Any] = {
            "name": tool_name,
            "arguments": arguments,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
            },
        }
        extra_secrets: tuple[str, ...] = ()
        if request_state is not None:
            params["requestState"] = request_state
            extra_secrets = (request_state,)
        if input_responses is not None:
            params["inputResponses"] = input_responses

        envelope = self._send_jsonrpc(
            service,
            {"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/call", "params": params},
            mutating=mutating,
            extra_secrets=extra_secrets,
        )
        result = self._unwrap_result(service, envelope, extra_secrets)
        secrets = self._token_store.known_secrets() + extra_secrets
        if result.get("resultType") == "input_required":
            return _parse_approval_required(service, tool_name, arguments, result, mutating=mutating)
        if result.get("isError"):
            extracted = _extract_tool_payload(result)
            detail = scrub_secrets(
                str(extracted.get("text") if isinstance(extracted, dict) and "text" in extracted else extracted),
                secrets,
            )
            category = "auth" if any(marker in detail.lower() for marker in _AUTH_ERROR_MARKERS) else "upstream"
            raise GoogleMCPError(f"Google {service} MCP tool '{tool_name}' failed: {detail}", category=category)
        return _extract_tool_payload(result)
