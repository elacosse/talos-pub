from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from talos.agent import AgentRunner
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.improvements import (
    MAX_MESSAGES_LIMIT,
    MAX_TRACES_LIMIT,
    get_channel_messages,
    get_trace_detail,
    list_recent_traces,
    save_improvement_bundle,
)
from talos.tool_executor import execute_tool
from talos.tool_schemas import IMPROVEMENTS_TOOLS, mcp_tools
from talos.vault import VaultSandbox


def _make_sandbox(tmp_path: Path, channel_name: str = "improvements") -> VaultSandbox:
    vault_root = tmp_path / "vault"
    vault_root.mkdir(exist_ok=True)
    return VaultSandbox(
        VaultConfig(path=vault_root),
        ChannelConfig(name=channel_name, title=channel_name.title()),
    )


def _record_sample_trace(
    store: ConversationStore,
    *,
    trace_id: str,
    channel: str = "papers",
    status: str = "error",
    error_summary: str = "Tool failed with Bearer sk-secret12345678901234567890",
    created_ts: float | None = None,
) -> None:
    store.start_trace(
        trace_id=trace_id,
        channel=channel,
        kind="turn",
        backend="pi",
        model="qwen3",
    )
    if created_ts is not None:
        with store._connect() as conn:
            conn.execute("UPDATE traces SET created_ts = ? WHERE trace_id = ?", (created_ts, trace_id))
    store.log_trace_events(trace_id, [(1, "user_turn", {"text": "Summarize this paper"})])
    store.log_model_call(
        channel,
        "pi",
        "qwen3",
        "turn",
        {"system_prompt": "Be helpful"},
        "Tried to call tool",
        status=status,
        duration_seconds=1.25,
        trace_id=trace_id,
    )
    store.log_tool_call(
        channel,
        "zotero_search",
        json.dumps({"query": "attention"}),
        "Error: timeout",
        trace_id=trace_id,
        is_error=True,
        duration_ms=42.5,
    )
    store.finish_trace(
        trace_id=trace_id,
        status=status,
        duration_seconds=2.5,
        error_summary=error_summary,
    )


def test_list_recent_traces_filters_and_clamps_limits(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    now = time.time()
    _record_sample_trace(
        store, trace_id="tr-old", channel="papers", status="ok", error_summary="", created_ts=now - 7200
    )
    _record_sample_trace(store, trace_id="tr-err", channel="papers", status="error", created_ts=now - 60)
    _record_sample_trace(
        store, trace_id="tr-other", channel="notes", status="ok", error_summary="", created_ts=now - 30
    )

    filtered = list_recent_traces(store, channel="papers", status="error", since_hours=1.0, limit=10)
    assert [row["trace_id"] for row in filtered] == ["tr-err"]
    assert "sk-secret12345678901234567890" in filtered[0]["error_summary"]

    clamped_high = list_recent_traces(store, limit=MAX_TRACES_LIMIT + 100)
    assert len(clamped_high) == 3

    clamped_low = list_recent_traces(store, limit=0)
    assert len(clamped_low) == 1

    default_rows = list_recent_traces(store)
    assert len(default_rows) == 3

    with pytest.raises(ValueError, match="limit must be an integer"):
        list_recent_traces(store, limit=True)
    with pytest.raises(ValueError, match="limit must be an integer"):
        list_recent_traces(store, limit="bad")
    with pytest.raises(ValueError, match="since_hours must be a positive number"):
        list_recent_traces(store, since_hours=True)
    with pytest.raises(ValueError, match="since_hours must be a positive number"):
        list_recent_traces(store, since_hours="bad")
    with pytest.raises(ValueError, match="since_hours must be a positive number"):
        list_recent_traces(store, since_hours=0)


def test_get_trace_detail_returns_redacted_json_and_handles_missing(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    _record_sample_trace(store, trace_id="tr-1")

    raw = get_trace_detail(store, " tr-1 ")
    parsed = json.loads(raw)
    assert parsed["trace"]["trace_id"] == "tr-1"
    assert "sk-secret12345678901234567890" not in raw
    assert "observability dashboard" in parsed["notice"]
    assert len(parsed["events"]) == 1
    assert len(parsed["model_calls"]) == 1
    assert len(parsed["tool_logs"]) == 1
    assert parsed["has_error"] is True
    store.log_trace_events("tr-1", [(n, "large", {"data": "private" * 1000}) for n in range(2, 52)])
    large = json.loads(get_trace_detail(store, "tr-1"))
    assert len(large["events"]) == 40 and large["omitted"]["events"] == 11
    assert "private" not in json.dumps(large)

    with pytest.raises(ValueError, match="trace_id is required"):
        get_trace_detail(store, "   ")
    with pytest.raises(ValueError, match="Trace not found: missing"):
        get_trace_detail(store, "missing")


def test_get_channel_messages_redacts_secrets_and_protects_sensitive_channels(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    store.add_message("papers", "user", "Use api_key=supersecretvalue123")
    store.add_message("papers", "assistant", "Done")
    store.add_message("health-food-sport", "user", "Sensitive personal health entry")

    papers_res = get_channel_messages(store, "papers", limit=MAX_MESSAGES_LIMIT + 5)
    assert papers_res["redacted"] is False
    assert len(papers_res["messages"]) == 2
    assert "supersecretvalue123" in papers_res["messages"][0]["content"]

    health_res = get_channel_messages(store, "health-food-sport")
    assert health_res["redacted"] is False
    assert health_res["messages"][0]["content"] == "Sensitive personal health entry"

    with pytest.raises(ValueError, match="channel is required"):
        get_channel_messages(store, "   ")


def test_save_improvement_bundle_with_traces_and_collisions(tmp_path: Path) -> None:
    sandbox = _make_sandbox(tmp_path)
    store = ConversationStore(tmp_path / "talos.db")
    _record_sample_trace(store, trace_id="tr-full")
    store.start_trace(trace_id="tr-minimal", channel="notes", kind="turn", backend="openai", model="gpt-5")
    store.finish_trace(trace_id="tr-minimal", status="ok", duration_seconds=0.5, error_summary="")
    store.log_tool_call("notes", "list_files", "{}", "[]", trace_id="tr-minimal", is_error=False, duration_ms=1.0)

    fixed_now = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
    first = save_improvement_bundle(
        sandbox,
        store,
        title="Papers Zotero Timeout!",
        feedback="Search timed out with api_key=topsecret999.",
        target_channel="papers",
        notes="Happened right after adding a new paper.",
        trace_ids=["tr-full", "tr-full", " ", "tr-minimal", "tr-missing"],
        now=fixed_now,
    )
    assert first["path"] == "Improvements/2026-11-19-papers-zotero-timeout.md"
    assert first["trace_ids"] == ["tr-full", "tr-minimal", "tr-missing"]

    content = (sandbox.root / first["path"]).read_text(encoding="utf-8")
    assert "status: open" in content
    assert "target_channel: papers" in content
    assert "topsecret999" in content
    assert "## Context & Observations" in content
    assert "## Correlated Traces" in content
    assert "### Trace `tr-full`" in content
    assert "[ERROR]" in content
    assert "### Trace `tr-minimal`" in content
    assert "_Trace not found in store._" in content

    second = save_improvement_bundle(
        sandbox,
        store,
        title="Papers Zotero Timeout!",
        feedback="Second occurrence.",
        now=fixed_now,
    )
    assert second["path"] == "Improvements/2026-11-19-papers-zotero-timeout-2.md"
    second_content = (sandbox.root / second["path"]).read_text(encoding="utf-8")
    assert "trace_ids: []" in second_content
    assert "## Correlated Traces" not in second_content
    assert "## Context & Observations" not in second_content

    fallback_slug = save_improvement_bundle(
        sandbox,
        store,
        title="!!!",
        feedback="Non-alphanumeric title.",
        now=fixed_now,
    )
    assert fallback_slug["path"] == "Improvements/2026-11-19-improvement.md"

    with pytest.raises(ValueError, match="title is required"):
        save_improvement_bundle(sandbox, store, title="  ", feedback="Something")
    with pytest.raises(ValueError, match="feedback is required"):
        save_improvement_bundle(sandbox, store, title="Valid", feedback="  ")


def test_active_tools_exposes_improvements_tools_only_for_improvements_channel(tmp_path: Path) -> None:
    expected = {tool["function"]["name"] for tool in IMPROVEMENTS_TOOLS}
    assert expected == {
        "list_recent_traces",
        "get_trace_detail",
        "get_channel_messages",
        "save_improvement_bundle",
    }

    imp_tools = AgentRunner._active_tools(_make_sandbox(tmp_path, "improvements"))
    imp_names = {tool["function"]["name"] for tool in imp_tools}
    assert expected.issubset(imp_names)
    mcp_names = {tool["name"] for tool in mcp_tools(imp_tools)}
    assert expected.issubset(mcp_names)

    for other in ("papers", "notes", "health-food-sport"):
        other_names = {tool["function"]["name"] for tool in AgentRunner._active_tools(_make_sandbox(tmp_path, other))}
        assert expected.isdisjoint(other_names)


def test_execute_tool_dispatches_and_enforces_improvements_permission(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    _record_sample_trace(store, trace_id="tr-exec", channel="papers", status="error")
    store.add_message("papers", "user", "Paper lookup failed")

    imp_sandbox = _make_sandbox(tmp_path, "improvements")
    status_out: list[bool] = []
    traces_json = execute_tool(
        imp_sandbox,
        store,
        "list_recent_traces",
        {"channel": "papers", "status": "error", "limit": 5},
        status_out=status_out,
    )
    assert status_out == [False]
    assert json.loads(traces_json)[0]["trace_id"] == "tr-exec"

    detail_json = execute_tool(imp_sandbox, store, "get_trace_detail", {"trace_id": "tr-exec"})
    assert json.loads(detail_json)["trace"]["trace_id"] == "tr-exec"

    msgs_json = execute_tool(imp_sandbox, store, "get_channel_messages", {"channel": "papers", "limit": 5})
    assert json.loads(msgs_json)["messages"][0]["content"] == "Paper lookup failed"

    bundle_json = execute_tool(
        imp_sandbox,
        store,
        "save_improvement_bundle",
        {
            "title": "Fix paper lookup",
            "feedback": "Lookup failed on Zotero timeout",
            "target_channel": "papers",
            "trace_ids": ["tr-exec"],
        },
    )
    bundle = json.loads(bundle_json)
    assert bundle["path"].startswith("Improvements/")
    assert (imp_sandbox.root / bundle["path"]).is_file()

    other_sandbox = _make_sandbox(tmp_path, "papers")
    for name in ("list_recent_traces", "get_trace_detail", "get_channel_messages", "save_improvement_bundle"):
        denied_status: list[bool] = []
        denied = execute_tool(other_sandbox, store, name, {}, status_out=denied_status)
        assert denied_status == [True]
        assert "not enabled for this channel" in denied


def test_improvements_end_to_end_captures_other_channel_trace(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    papers_sandbox = _make_sandbox(tmp_path, "papers")
    imp_sandbox = _make_sandbox(tmp_path, "improvements")

    papers_client = MagicMock()
    papers_client.responses.create.return_value = SimpleNamespace(output=[], output_text="Echoed reply")
    papers_runner = AgentRunner(AgentConfig(model="test-model"), store, openai_client=papers_client)
    assert papers_runner.run_turn(papers_sandbox, "Summarize attention paper") == "Echoed reply"

    recorded = store.list_traces(channel="papers", limit=1)
    assert len(recorded) == 1
    papers_trace_id = recorded[0]["trace_id"]

    imp_client = MagicMock()
    imp_client.responses.create.side_effect = [
        SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="function_call",
                    name="list_recent_traces",
                    arguments=json.dumps({"channel": "papers", "limit": 5}),
                    call_id="c1",
                )
            ],
            output_text="",
        ),
        SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="function_call",
                    name="save_improvement_bundle",
                    arguments=json.dumps(
                        {
                            "title": "Stop echoing in papers",
                            "feedback": "Papers channel echoed my prompt back.",
                            "target_channel": "papers",
                            "trace_ids": [papers_trace_id],
                        }
                    ),
                    call_id="c2",
                )
            ],
            output_text="",
        ),
        SimpleNamespace(output=[], output_text="Saved improvement bundle."),
    ]
    imp_runner = AgentRunner(AgentConfig(model="test-model"), store, openai_client=imp_client)
    reply = imp_runner.run_turn(imp_sandbox, "Fix papers channel echoing")
    assert reply == "Saved improvement bundle."

    bundles = list((imp_sandbox.root / "Improvements").glob("*.md"))
    assert len(bundles) == 1
    bundle_text = bundles[0].read_text(encoding="utf-8")
    assert papers_trace_id in bundle_text
    assert "Stop echoing in papers" in bundle_text
