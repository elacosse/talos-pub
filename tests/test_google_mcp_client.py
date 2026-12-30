from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from talos.google_mcp.auth import GoogleMCPError, GoogleOAuthTokenStore, scrub_secrets
from talos.google_mcp.client import (
    GoogleMCPClient,
    MCPApprovalRequired,
    _extract_tool_payload,
    _parse_approval_required,
)
from talos.google_mcp.registry import GoogleMCPConfig, GoogleMCPServiceOverride


def _write_client_secret(creds_dir: Path, *, secret: str = "s3cr3t-client") -> None:
    creds_dir.mkdir(parents=True, exist_ok=True)
    (creds_dir / "client_secret.json").write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "cid-123",
                    "client_secret": secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )


def _write_token(
    creds_dir: Path,
    *,
    access_token: str = "ya29.valid-access",
    refresh_token: str = "1//valid-refresh",
    expires_at: float = 9999999999.0,
) -> None:
    creds_dir.mkdir(parents=True, exist_ok=True)
    (creds_dir / "token.json").write_text(
        json.dumps(
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": expires_at,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )


def test_scrub_secrets() -> None:
    raw = 'Bearer ya29.abc123 {"refresh_token": "1//xyz", "requestState": "state-1"} custom-secret'
    cleaned = scrub_secrets(raw, extra_secrets=("custom-secret", ""))
    assert "ya29.abc123" not in cleaned
    assert "1//xyz" not in cleaned
    assert "state-1" not in cleaned
    assert "custom-secret" not in cleaned


def test_extract_tool_payload_variants() -> None:
    assert _extract_tool_payload({"structuredContent": {"items": [1]}}) == {"items": [1]}
    assert _extract_tool_payload({"content": [{"text": '{"ok": true}'}]}) == {"ok": True}
    assert _extract_tool_payload({"content": [{"text": "plain text"}]}) == {"text": "plain text"}
    assert _extract_tool_payload({"content": []}) == {}
    assert _extract_tool_payload({"other": 1}) == {"other": 1}


def test_parse_approval_required_enum_and_oneof() -> None:
    res = _parse_approval_required(
        "gmail",
        "send_message",
        {"to": "a@b.com"},
        {
            "requestState": "rs-secret",
            "inputRequests": {
                "req1": {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "message": "Allow send?",
                        "requestedSchema": {
                            "properties": {
                                "decision": {
                                    "enum": ["ALLOW_ONCE", "DENY_ONCE"],
                                    "enumNames": ["Allow once", "Don't allow"],
                                }
                            }
                        },
                    },
                }
            },
        },
        mutating=True,
    )
    assert res.service == "gmail"
    assert res.prompt.choices[0].label == "Allow once"

    res_oneof = _parse_approval_required(
        "calendar",
        "delete_event",
        {},
        {
            "requestState": "rs-2",
            "inputRequests": {
                "req1": {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "requestedSchema": {
                            "properties": {"choice": {"oneOf": [{"const": "YES", "title": "Yes"}, {"const": "NO"}]}}
                        },
                    },
                }
            },
        },
        mutating=True,
    )
    assert [c.label for c in res_oneof.prompt.choices] == ["Yes", "NO"]


@pytest.mark.parametrize(
    "payload",
    [
        {"requestState": "", "inputRequests": {}},
        {"requestState": "rs", "inputRequests": {}},
        {"requestState": "rs", "inputRequests": {"k": {"method": "other"}}},
        {"requestState": "rs", "inputRequests": {"k": {"method": "elicitation/create", "params": {"mode": "url"}}}},
        {
            "requestState": "rs",
            "inputRequests": {
                "k": {"method": "elicitation/create", "params": {"mode": "form", "requestedSchema": {"properties": {}}}}
            },
        },
        {
            "requestState": "rs",
            "inputRequests": {
                "k": {
                    "method": "elicitation/create",
                    "params": {"mode": "form", "requestedSchema": {"properties": {"f": "bad"}}},
                }
            },
        },
        {
            "requestState": "rs",
            "inputRequests": {
                "k": {
                    "method": "elicitation/create",
                    "params": {"mode": "form", "requestedSchema": {"properties": {"f": {"type": "string"}}}},
                }
            },
        },
        {
            "requestState": "rs",
            "inputRequests": {
                "k": {
                    "method": "elicitation/create",
                    "params": {"mode": "form", "requestedSchema": {"properties": {"f": {"oneOf": ["bad"]}}}},
                }
            },
        },
        {
            "requestState": "rs",
            "inputRequests": {
                "k": {
                    "method": "elicitation/create",
                    "params": {"mode": "form", "requestedSchema": {"properties": {"f": {"oneOf": [{"const": ""}]}}}},
                }
            },
        },
    ],
)
def test_parse_approval_required_rejects_invalid(payload: dict[str, Any]) -> None:
    with pytest.raises(GoogleMCPError) as exc:
        _parse_approval_required("calendar", "op", {}, payload, mutating=False)
    assert exc.value.category == "unsupported_approval"


def test_oauth_store_auth_exchange_and_refresh(tmp_path: Path) -> None:
    store_no_scopes = GoogleOAuthTokenStore(tmp_path, scopes=())
    with pytest.raises(GoogleMCPError, match="No Google Workspace MCP services"):
        store_no_scopes.build_authorization_url()

    store_missing = GoogleOAuthTokenStore(tmp_path, scopes=("https://www.googleapis.com/auth/calendar",))
    with pytest.raises(GoogleMCPError, match="not found"):
        store_missing.build_authorization_url()

    (tmp_path / "client_secret.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(GoogleMCPError, match="Could not read"):
        store_missing.build_authorization_url()

    (tmp_path / "client_secret.json").write_text("[]", encoding="utf-8")
    with pytest.raises(GoogleMCPError, match="Invalid"):
        store_missing.build_authorization_url()

    (tmp_path / "client_secret.json").write_text('{"installed": {"client_id": "a"}}', encoding="utf-8")
    with pytest.raises(GoogleMCPError, match="client_id and client_secret"):
        store_missing.build_authorization_url()

    _write_client_secret(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "authorization_code" in body:
            return httpx.Response(200, json={"access_token": "ya29.new", "refresh_token": "1//ref", "expires_in": 3600})
        return httpx.Response(200, json={"access_token": "ya29.refreshed", "expires_in": 3600})

    now = [1000.0]
    http = httpx.Client(transport=httpx.MockTransport(handler))
    store = GoogleOAuthTokenStore(
        tmp_path,
        scopes=("https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/gmail.readonly"),
        http_client=http,
        clock=lambda: now[0],
    )
    url = store.build_authorization_url(state="st1")
    assert "state=st1" in url
    assert "gmail.readonly" in url

    exchanged = store.exchange_code("code-1")
    assert Path(exchanged["token_path"]).exists()
    assert stat.S_IMODE(store.token_path.stat().st_mode) == 0o600
    assert store.get_access_token() == "ya29.new"

    now[0] = 5000.0
    assert store.get_access_token() == "ya29.refreshed"
    http.close()


def test_oauth_store_error_paths(tmp_path: Path) -> None:
    _write_client_secret(tmp_path)
    store = GoogleOAuthTokenStore(tmp_path, scopes=("s",))
    with pytest.raises(GoogleMCPError, match="not found"):
        store.get_access_token()

    (tmp_path / "token.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(GoogleMCPError, match="Could not read"):
        store.get_access_token()

    (tmp_path / "token.json").write_text("[]", encoding="utf-8")
    with pytest.raises(GoogleMCPError, match="Invalid"):
        store.get_access_token()

    _write_token(tmp_path, refresh_token="", expires_at=0.0)
    with pytest.raises(GoogleMCPError, match="no refresh_token"):
        store.get_access_token()

    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    def transport_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("s3cr3t-client fail")

    for h, cat in (
        (timeout_handler, "timeout"),
        (transport_handler, "transport"),
        (lambda _r: httpx.Response(400, text="bad_grant s3cr3t-client"), "auth"),
        (lambda _r: httpx.Response(200, text="not-json"), "auth"),
        (lambda _r: httpx.Response(200, json={"no_token": True}), "auth"),
    ):
        http = httpx.Client(transport=httpx.MockTransport(h))
        st = GoogleOAuthTokenStore(tmp_path, scopes=("s",), http_client=http)
        with pytest.raises(GoogleMCPError) as exc:
            st.exchange_code("c")
        assert exc.value.category == cat
        assert "s3cr3t-client" not in str(exc.value)
        http.close()


def test_client_list_tools_caching_pagination_and_call_tool(tmp_path: Path) -> None:
    _write_client_secret(tmp_path)
    _write_token(tmp_path)
    calls: list[dict[str, Any]] = []
    unauthorized_once = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "ya29.retry-ok", "expires_in": 3600})
        body = json.loads(request.content.decode())
        calls.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        if unauthorized_once[0]:
            unauthorized_once[0] = False
            return httpx.Response(401, text="expired")
        if body["method"] == "tools/list":
            if "cursor" not in body["params"]:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "tools": [{"name": "list_events", "annotations": {"readOnlyHint": True}}],
                            "nextCursor": "p2",
                        },
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"create_event"}]}}\ndata: [DONE]\n',
            )
        if body["params"]["name"] == "approve_me":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "resultType": "input_required",
                        "requestState": "rs-secret",
                        "inputRequests": {
                            "k": {
                                "method": "elicitation/create",
                                "params": {
                                    "mode": "form",
                                    "message": "Approve?",
                                    "requestedSchema": {"properties": {"d": {"enum": ["ALLOW_ONCE"]}}},
                                },
                            }
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": {"ok": True}}},
        )

    cfg = GoogleMCPConfig(
        enabled=True,
        credentials_dir=str(tmp_path),
        services=["calendar", "gmail"],
        service_overrides={"gmail": GoogleMCPServiceOverride(readonly=True)},
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = GoogleMCPClient(cfg, http_client=http)

    tools = client.list_tools("calendar")
    assert [t["name"] for t in tools] == ["list_events", "create_event"]
    assert "mcp-name" not in calls[1]["headers"]
    # Cached call makes no new HTTP request
    prev_len = len(calls)
    assert len(client.list_tools("calendar")) == 2
    assert len(calls) == prev_len

    res = client.call_tool("calendar", "list_events", {"calendarId": "primary"})
    assert res == {"ok": True}
    assert calls[-1]["headers"]["mcp-name"] == "list_events"

    approval = client.call_tool(
        "calendar", "approve_me", {}, mutating=True, request_state="rs-old", input_responses={"k": {"action": "accept"}}
    )
    assert isinstance(approval, MCPApprovalRequired)

    with pytest.raises(GoogleMCPError) as exc:
        client.call_tool("gmail", "send_message", {}, mutating=True)
    assert exc.value.category == "readonly"
    http.close()


def test_client_error_and_protocol_paths(tmp_path: Path) -> None:
    _write_client_secret(tmp_path)
    _write_token(tmp_path)
    cfg = GoogleMCPConfig(enabled=True, credentials_dir=str(tmp_path), services=["gmail"])

    cases: list[tuple[Any, str, bool]] = [
        (lambda _r: (_ for _ in ()).throw(httpx.TimeoutException("t")), "timeout", True),
        (lambda _r: (_ for _ in ()).throw(httpx.ConnectError("ya29.valid-access")), "transport", True),
        (lambda _r: httpx.Response(403, text="forbidden"), "auth", False),
        (lambda _r: httpx.Response(500, text="boom"), "upstream", False),
        (lambda _r: httpx.Response(200, text="not-json"), "protocol", False),
        (lambda _r: httpx.Response(200, json=[1, 2]), "protocol", False),
        (
            lambda _r: httpx.Response(200, headers={"content-type": "text/event-stream"}, text="data: {bad\n"),
            "protocol",
            False,
        ),
        (
            lambda _r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text="event: ping\n\ndata: []\ndata: \n"
            ),
            "protocol",
            False,
        ),
        (lambda _r: httpx.Response(200, json={"error": {"message": "unauthorized token"}}), "auth", False),
        (lambda _r: httpx.Response(200, json={"error": "plain error"}), "upstream", False),
        (lambda _r: httpx.Response(200, json={"result": "bad"}), "protocol", False),
        (
            lambda _r: httpx.Response(200, json={"result": {"isError": True, "content": [{"text": "bad request"}]}}),
            "upstream",
            False,
        ),
    ]
    for fn, cat, uncertain in cases:
        http = httpx.Client(transport=httpx.MockTransport(fn))
        client = GoogleMCPClient(cfg, http_client=http)
        with pytest.raises(GoogleMCPError) as exc:
            client.call_tool("gmail", "send", {}, mutating=True)
        assert exc.value.category == cat
        assert exc.value.uncertain is uncertain
        assert "ya29.valid-access" not in str(exc.value)
        http.close()

    http = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"result": {"tools": "bad"}}))
    )
    client = GoogleMCPClient(cfg, http_client=http)
    with pytest.raises(GoogleMCPError, match="omitted tools list"):
        client.list_tools("gmail")
    http.close()

    from unittest.mock import patch

    real_client = httpx.Client

    def _make_mock_client(*_args: Any, **_kwargs: Any) -> httpx.Client:
        return real_client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json={"access_token": "ya29.ok", "expires_in": 3600, "result": {"structuredContent": {"ok": True}}},
                )
            )
        )

    with patch("talos.google_mcp.client.httpx.Client", side_effect=_make_mock_client):
        store_owned = GoogleOAuthTokenStore(tmp_path, scopes=("s",))
        store_owned.exchange_code("c1")
        client_owned = GoogleMCPClient(cfg)
        assert client_owned.call_tool("gmail", "ping", {}) == {"ok": True}

    # Repeated cursor and pagination cap guards + cache TTL expiry
    http_dup = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"result": {"tools": [], "nextCursor": "loop"}})
        )
    )
    with pytest.raises(GoogleMCPError, match="repeated cursor"):
        GoogleMCPClient(cfg, http_client=http_dup).list_tools("gmail")
    http_dup.close()

    page = [0]

    def _endless(_r: httpx.Request) -> httpx.Response:
        page[0] += 1
        return httpx.Response(200, json={"result": {"tools": [], "nextCursor": f"p{page[0]}"}})

    http_cap = httpx.Client(transport=httpx.MockTransport(_endless))
    with pytest.raises(GoogleMCPError, match="pagination limit"):
        GoogleMCPClient(cfg, http_client=http_cap).list_tools("gmail")
    http_cap.close()

    now = [10.0]
    fetches = [0]

    def _ttl_handler(_r: httpx.Request) -> httpx.Response:
        fetches[0] += 1
        return httpx.Response(200, json={"result": {"tools": [{"name": "t"}]}})

    http_ttl = httpx.Client(transport=httpx.MockTransport(_ttl_handler))
    c_ttl = GoogleMCPClient(cfg, http_client=http_ttl, tools_cache_ttl_seconds=60.0, clock=lambda: now[0])
    c_ttl.list_tools("gmail")
    now[0] = 30.0
    c_ttl.list_tools("gmail")
    assert fetches[0] == 1
    now[0] = 100.0
    c_ttl.list_tools("gmail")
    assert fetches[0] == 2
    c_ttl.list_tools("gmail", force_refresh=True)
    assert fetches[0] == 3
    http_ttl.close()


def test_oauth_invalid_grant_cached_until_token_file_changes(tmp_path):
    import os

    (tmp_path / "client_secret.json").write_text(
        json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}), encoding="utf-8"
    )
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"access_token": "ya29.old", "refresh_token": "1//dead", "expires_at": 0.0}),
        encoding="utf-8",
    )
    calls = [0]
    responses = [
        httpx.Response(500, text="temporary"),
        httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token expired"}),
        httpx.Response(200, json={"access_token": "ya29.fresh", "expires_in": 3600}),
    ]

    def _handler(_r: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return responses[calls[0] - 1]

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    store = GoogleOAuthTokenStore(tmp_path, scopes=("s",), http_client=http, clock=lambda: 1000.0)

    # Non-invalid_grant error is not cached.
    with pytest.raises(GoogleMCPError, match="temporary"):
        store.get_access_token()
    assert calls[0] == 1

    # invalid_grant is cached for the same token.json mtime.
    with pytest.raises(GoogleMCPError, match="invalid_grant"):
        store.get_access_token()
    assert calls[0] == 2
    with pytest.raises(GoogleMCPError, match="invalid_grant"):
        store.get_access_token()
    assert calls[0] == 2

    # Replacing token.json with a newer mtime clears the cached failure.
    old_mtime = token_path.stat().st_mtime_ns
    token_path.write_text(
        json.dumps({"access_token": "ya29.newold", "refresh_token": "1//live", "expires_at": 0.0}),
        encoding="utf-8",
    )
    os.utime(token_path, ns=(old_mtime + 1_000_000, old_mtime + 1_000_000))
    assert store.get_access_token() == "ya29.fresh"
    assert calls[0] == 3
    http.close()
