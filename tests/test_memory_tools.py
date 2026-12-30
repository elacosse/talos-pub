from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from talos.agent import AgentRunner
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.memory.config import ChannelMemoryPolicy, InjectionConfig, LiveToolsConfig, MemoryConfig
from talos.memory.prompt import build_memory_context
from talos.memory.store import MemoryStore
from talos.memory.tools import active_memory_tools, execute_memory_tool
from talos.tool_executor import execute_tool
from talos.vault import VaultSandbox


def test_build_memory_context_truncation_topics_and_read_global(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    assert build_memory_context(store, MemoryConfig(enabled=False), "papers") == ""
    assert "## Global Memory" not in build_memory_context(store, MemoryConfig(enabled=True), "papers")

    store.write("global", "line1\nline2\nline3\n", allow_overwrite_index=True)
    store.write("global", "pref details\n", name="prefs.md")
    store.write("channel", "paper rule\n", "papers", allow_overwrite_index=True)
    store.write("channel", "zotero tips\n", "papers", name="zotero.md")

    cfg = MemoryConfig(
        enabled=True,
        injection=InjectionConfig(
            max_global_lines=2, max_global_chars=4000, max_channel_lines=100, max_channel_chars=4000
        ),
    )
    rendered = build_memory_context(store, cfg, "papers")
    assert "## Global Memory" in rendered
    assert "Truncated to prompt budget" in rendered
    assert "Topic notes: prefs.md" in rendered
    assert "## Channel Memory" in rendered
    assert "paper rule" in rendered
    assert "Topic notes: zotero.md" in rendered
    assert "## Memory Guidelines" in rendered

    # Empty index with topic notes still shows (empty) + Topic notes.
    store.write("channel", "only topic\n", "empty_idx", name="notes.md")
    rendered_empty = build_memory_context(store, cfg, "empty_idx")
    assert "(empty)\nTopic notes: notes.md" in rendered_empty

    # Brand new channel with neither index nor topics omits Channel Memory section.
    rendered_blank = build_memory_context(store, cfg, "brand_new")
    assert "## Channel Memory" not in rendered_blank

    # read_global = False omits global memory completely.
    cfg_no_global = MemoryConfig(
        enabled=True,
        channels={"papers": ChannelMemoryPolicy(read_global=False)},
    )
    rendered_no_global = build_memory_context(store, cfg_no_global, "papers")
    assert "## Global Memory" not in rendered_no_global
    assert "prefs.md" not in rendered_no_global
    assert "## Channel Memory" in rendered_no_global


def test_execute_memory_tool_permissions_and_dispatch(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    ro_policy = ChannelMemoryPolicy(read_global=True, write_global=False, write_channel=False)
    assert {t["function"]["name"] for t in active_memory_tools(ro_policy)} == {"memory_list", "memory_read"}

    full_policy = ChannelMemoryPolicy(read_global=True, write_global=True, write_channel=True)
    assert len(active_memory_tools(full_policy)) == 6

    assert "Appended" in execute_memory_tool(
        store, full_policy, "papers", "memory_append", {"scope": "channel", "entry": "rule 1"}
    )
    assert "rule 1" in execute_memory_tool(store, full_policy, "papers", "memory_read", {"scope": "channel"})
    assert "Edited" in execute_memory_tool(
        store, full_policy, "papers", "memory_edit", {"scope": "channel", "old_text": "rule 1", "new_text": "rule 2"}
    )
    assert "Wrote" in execute_memory_tool(
        store, full_policy, "papers", "memory_write", {"scope": "channel", "name": "topic.md", "content": "# Topic\n"}
    )
    listed = execute_memory_tool(store, full_policy, "papers", "memory_list", {"scope": "channel"})
    assert listed["topics"] == ["topic.md"]
    assert "Deleted" in execute_memory_tool(
        store, full_policy, "papers", "memory_delete", {"scope": "channel", "name": "topic.md"}
    )

    # Other channel cannot see papers' memory.
    assert execute_memory_tool(store, full_policy, "other", "memory_read", {"scope": "channel"}) == ""

    # Permission checks.
    with pytest.raises(PermissionError, match="write global"):
        execute_memory_tool(store, ro_policy, "papers", "memory_append", {"scope": "global", "entry": "nope"})
    with pytest.raises(PermissionError, match="write channel"):
        execute_memory_tool(store, ro_policy, "papers", "memory_append", {"scope": "channel", "entry": "nope"})
    no_global_read = ChannelMemoryPolicy(read_global=False)
    with pytest.raises(PermissionError, match="read global"):
        execute_memory_tool(store, no_global_read, "papers", "memory_read", {"scope": "global"})
    with pytest.raises(ValueError, match="scope"):
        execute_memory_tool(store, full_policy, "papers", "memory_list", {"scope": "other"})
    with pytest.raises(ValueError, match="Unknown memory tool"):
        execute_memory_tool(store, full_policy, "papers", "memory_bogus", {"scope": "channel"})
    with pytest.raises(ValueError, match="entry"):
        execute_memory_tool(store, full_policy, "papers", "memory_append", {"scope": "channel", "entry": None})
    with pytest.raises(ValueError, match="name"):
        execute_memory_tool(store, full_policy, "papers", "memory_read", {"scope": "channel", "name": 123})


def test_tool_executor_blocks_memory_tools_when_disabled(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    store = ConversationStore(tmp_path / "talos.db")
    status: list[bool] = []
    out = execute_tool(sandbox, store, "memory_list", {"scope": "global"}, status_out=status)
    assert status == [True]
    assert "Memory tools are not enabled" in out


def test_cross_backend_prompt_injection_obsidian_live_read_and_tools(tmp_path: Path) -> None:
    mem_cfg = MemoryConfig(enabled=True, live_tools=LiveToolsConfig(enabled=True))
    mem_store = MemoryStore(tmp_path)
    mem_store.write("global", "User prefers metric units.\n", allow_overwrite_index=True)

    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    conv_store = ConversationStore(tmp_path / "talos.db")

    # 1. OpenAI backend: tool call invokes memory_append + prompt receives global memory.
    client = MagicMock()
    call = SimpleNamespace(
        type="function_call",
        call_id="tc1",
        name="memory_append",
        arguments=json.dumps({"scope": "channel", "entry": "Likes dark roast coffee"}),
    )
    client.responses.create.side_effect = [
        SimpleNamespace(status="completed", output=[call], output_text=""),
        SimpleNamespace(status="completed", output=[], output_text="Saved!"),
    ]
    runner_oai = AgentRunner(
        AgentConfig(backend="openai"),
        conv_store,
        openai_client=client,
        memory_cfg=mem_cfg,
    )
    assert runner_oai.run_turn(sandbox, "Remember I like dark roast") == "Saved!"
    first_input = client.responses.create.call_args_list[0].kwargs["input"]
    assert "User prefers metric units." in first_input[1]["content"]
    assert "Likes dark roast coffee" in mem_store.read("channel", "general")

    # Simulate direct Obsidian edit: next turn sees it immediately without restart.
    (tmp_path / "Agents/Memory/global.md").write_text("Edited directly in Obsidian.\n", encoding="utf-8")

    # 2. Pi backend receives updated Obsidian memory + memory tools.
    runner_pi = AgentRunner(
        AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="local"),
        conv_store,
        memory_cfg=mem_cfg,
    )
    pi_events = [
        {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "pi-ok"}]},
        },
        {"type": "agent_end"},
    ]
    with patch(
        "talos.backends.pi_local.run_pi",
        return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, pi_events)), ""),
    ) as run_pi:
        assert runner_pi.run_turn(sandbox, "hi") == "pi-ok"
    assert "Edited directly in Obsidian." in run_pi.call_args.args[1]
    assert "memory_append" in {tool["name"] for tool in run_pi.call_args.args[2]}
