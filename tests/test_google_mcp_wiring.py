from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from talos.agent import AgentRunner
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.google_mcp.client import GoogleMCPClient
from talos.google_mcp.registry import GoogleMCPConfig
from talos.tool_executor import execute_tool
from talos.vault import VaultSandbox


class _FakeGoogleMCPClient(GoogleMCPClient):
    def __init__(self, cfg: GoogleMCPConfig) -> None:
        super().__init__(cfg)
        self.called: list[tuple[str, str, dict[str, Any]]] = []

    def list_tools(self, service: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        return [{"name": "list_events", "annotations": {"readOnlyHint": True}}]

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
        self.called.append((service, tool_name, arguments))
        return {"events": []}


def test_agent_wiring_and_tool_executor(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    cfg = GoogleMCPConfig(enabled=True, services=["calendar", "gmail"])
    client = _FakeGoogleMCPClient(cfg)
    runner = AgentRunner(
        AgentConfig(backend="openai", model="gpt-4o"),
        store,
        google_mcp_cfg=cfg,
        google_mcp_client=client,
        authorized_user_id=99,
    )
    assert runner.google_mcp_client() is client

    runner_lazy = AgentRunner(AgentConfig(backend="openai", model="gpt-4o"), store, google_mcp_cfg=cfg)
    assert isinstance(runner_lazy.google_mcp_client(), GoogleMCPClient)

    ch_on = ChannelConfig(name="gtd", title="GTD", google_mcp=["calendar"])
    ch_off = ChannelConfig(name="notes", title="Notes", google_mcp=[])
    sb_on = VaultSandbox(VaultConfig(path=tmp_path), ch_on)
    sb_off = VaultSandbox(VaultConfig(path=tmp_path), ch_off)

    on_names = [t["function"]["name"] for t in runner._channel_active_tools(sb_on)]
    off_names = [t["function"]["name"] for t in runner._channel_active_tools(sb_off)]
    assert "gws_calendar__list_events" in on_names
    assert "gws_gmail__list_events" not in on_names
    assert "gws_calendar__list_events" not in off_names

    # _for_channel preserves google_mcp_cfg and client
    ch_override = ChannelConfig(name="gtd", title="GTD", agent_model="gpt-4o-mini", google_mcp=["calendar"])
    sb_override = VaultSandbox(VaultConfig(path=tmp_path), ch_override)
    forked = runner._for_channel(sb_override)
    assert forked.google_mcp_cfg is cfg
    assert forked.google_mcp_client() is client

    # Tool executor routes gws_ tools and enforces channel opt-in
    exec_fn = runner._tool_executor(sb_on)
    out = json.loads(exec_fn(sb_on, store, "gws_calendar__list_events", {"calendarId": "primary"}))
    assert out["service"] == "calendar"
    assert '<untrusted_google_content service="calendar">' in out["untrusted_content"]

    err_out = execute_tool(
        sb_off,
        store,
        "gws_calendar__list_events",
        {},
        google_mcp_cfg=cfg,
        google_mcp_client=client,
    )
    assert err_out.startswith("Error: Google calendar MCP is not enabled")
