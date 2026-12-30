from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from talos.config import ChannelConfig
from talos.conversation_store import ConversationStore
from talos.memory.config import ChannelMemoryPolicy, DreamConfig, MemoryConfig
from talos.memory.dream import DreamRunner
from talos.memory.state import MemoryDreamStateStore
from talos.memory.store import MemoryStore


def _tc(call_id: str, name: str, args: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _resp(content: str = "", tool_calls: list[SimpleNamespace] | None = None) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))])


def test_state_store_batching_truncation_counts_and_error_propagation(tmp_path: Path) -> None:
    empty_db = tmp_path / "fresh.db"
    state_store = MemoryDreamStateStore(empty_db)
    assert state_store.latest_message_id("general") == 0
    assert state_store.count_new_messages("general", 0) == 0
    assert state_store.fetch_message_batch("general", 0, max_messages=10, max_chars=1000) == []

    # Real SQLite OperationalErrors (not "no such table") must be re-raised.
    with patch.object(state_store, "_connect", side_effect=sqlite3.OperationalError("database is locked")):
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state_store.latest_message_id("general")
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state_store.count_new_messages("general", 0)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state_store.fetch_message_batch("general", 0, max_messages=10, max_chars=1000)

    conv = ConversationStore(tmp_path / "talos.db")
    ids = [conv.add_message("general", "user", f"message-{i}-" + ("x" * 120)) for i in range(5)]
    st = MemoryDreamStateStore(tmp_path / "talos.db")
    assert st.latest_message_id("general") == ids[-1]
    assert st.count_new_messages("general", ids[0]) == 4

    # The caller receives the whole oversized message to process in sections.
    small_batch = st.fetch_message_batch("general", 0, max_messages=10, max_chars=90)
    assert len(small_batch) == 1
    assert small_batch[0]["id"] == ids[0]
    assert small_batch[0]["content"] == "message-0-" + ("x" * 120)
    conv.add_message("short", "user", "a" * 20)
    conv.add_message("short", "user", "b" * 20)
    assert len(st.fetch_message_batch("short", 0, max_messages=10, max_chars=90)) == 1

    seeded = st.seed_channel_cursor("general")
    assert seeded.last_message_id == ids[-1]
    assert st.seed_channel_cursor("general").last_message_id == ids[-1]
    assert [s.scope for s in st.list_states()] == ["channel:general"]


def test_dream_sections_commit_only_after_all_succeed(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    message_id = conv.add_message("papers", "user", "A" * 100 + "B" * 100)
    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_transcript_chars=100, max_steps=2))
    client = MagicMock()
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    channel = ChannelConfig(name="papers", title="Papers")
    client.chat.completions.create.side_effect = [
        _resp(tool_calls=[_tc("a", "memory_write", {"scope": "channel", "content": "staged"})]),
        _resp(content="first done"),
        RuntimeError("failure"),
    ]
    result = runner.run_channel_dream(channel)
    assert result.status == "error" and result.last_message_id == 0
    assert MemoryStore(tmp_path).read("channel", "papers") == ""
    client.chat.completions.create.side_effect = [_resp(content="done")] * 10
    result = runner.run_channel_dream(channel)
    assert result.status == "ok" and result.last_message_id == message_id


def test_incomplete_dream_response_does_not_commit_or_advance(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    conv.add_message("papers", "user", "review")
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="partial", tool_calls=None))]
    )
    runner = DreamRunner(tmp_path, MemoryConfig(enabled=True), conv, openai_client=client)
    result = runner.run_channel_dream(ChannelConfig(name="papers", title="Papers"))
    assert result.status == "error" and result.last_message_id == 0
    assert result.summary == "Dream model response was incomplete."
    client.chat.completions.create.return_value.choices[0].finish_reason = "tool_calls"
    assert runner.run_channel_dream(ChannelConfig(name="papers", title="Papers")).status == "error"
    tool_response = _resp(tool_calls=[_tc("a", "memory_list", {"scope": "channel"})])
    tool_response.choices[0].finish_reason = "tool_calls"
    client.chat.completions.create.side_effect = [tool_response, _resp(content="done")]
    assert runner.run_channel_dream(ChannelConfig(name="papers", title="Papers")).status == "ok"


def test_dream_recovers_pending_commit_before_reprocessing(tmp_path: Path) -> None:
    from talos.memory import store as module

    conv = ConversationStore(tmp_path / "talos.db")
    message_id = conv.add_message("papers", "user", "review")
    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=3))
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _resp(
            tool_calls=[
                _tc("a", "memory_write", {"scope": "channel", "content": "index"}),
                _tc("b", "memory_write", {"scope": "channel", "name": "topic.md", "content": "topic"}),
            ]
        ),
        _resp(content="done"),
    ]
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    ch = ChannelConfig(name="papers", title="Papers")
    actual_write = module._atomic_write
    attempts = 0

    def interrupt(target: Path, content: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            raise OSError("interrupted")
        actual_write(target, content)

    with patch.object(module, "_atomic_write", side_effect=interrupt), pytest.raises(OSError):
        runner.run_channel_dream(ch)
    assert runner.state_store.get_state("channel:papers") is None
    client.reset_mock()
    result = DreamRunner(tmp_path, cfg, conv, openai_client=client).run_channel_dream(ch)
    assert result.status == "skipped" and result.last_message_id == message_id
    client.chat.completions.create.assert_not_called()
    assert MemoryStore(tmp_path).read("channel", "papers", "topic.md") == "topic"


def test_dream_recovers_commit_during_error_handling(tmp_path: Path) -> None:
    from talos.memory import store as module

    conv = ConversationStore(tmp_path / "talos.db")
    message_id = conv.add_message("papers", "user", "review")
    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=3))
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _resp(tool_calls=[_tc("a", "memory_write", {"scope": "channel", "content": "index"})]),
        _resp(content="done"),
    ]
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    actual_write = module._atomic_write

    def interrupt_after_write(path: Path, content: str) -> None:
        actual_write(path, content)
        raise OSError("interrupted")

    with patch.object(module, "_atomic_write", side_effect=interrupt_after_write):
        result = runner.run_channel_dream(ChannelConfig(name="papers", title="Papers"))
    assert result.status == "ok" and result.last_message_id == message_id
    assert result.summary == "Dream commit recovered."


def test_global_dream_failure_and_recovery(tmp_path: Path) -> None:
    from talos.memory import store as module

    conv = ConversationStore(tmp_path / "talos.db")
    MemoryStore(tmp_path).write("channel", "context", "papers", allow_overwrite_index=True)
    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=3))
    client = MagicMock()
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    channels = {"papers": ChannelConfig(name="papers", title="Papers")}
    client.chat.completions.create.side_effect = RuntimeError("offline")
    assert runner.run_global_dream(channels).status == "error"
    assert runner.run_global_dream(channels).status == "error"
    client.chat.completions.create.side_effect = [
        _resp(tool_calls=[_tc("a", "memory_write", {"scope": "global", "content": "global"})]),
        _resp(content="done"),
    ]
    actual_write = module._atomic_write

    def interrupt_after_write(path: Path, content: str) -> None:
        actual_write(path, content)
        raise OSError("interrupted")

    with patch.object(module, "_atomic_write", side_effect=interrupt_after_write):
        result = runner.run_global_dream(channels)
    assert result.status == "ok" and result.summary == "Dream commit recovered."


def test_dream_exhaustion_reduces_batch_and_persists_block(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    first = conv.add_message("papers", "user", "first")
    conv.add_message("papers", "user", "second")
    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=1))
    client = MagicMock()
    client.chat.completions.create.return_value = _resp(tool_calls=[_tc("a", "memory_list", {"scope": "channel"})])
    ch = ChannelConfig(name="papers", title="Papers")
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    assert runner.run_channel_dream(ch).status == "error"
    state = runner.state_store.get_state("channel:papers")
    assert state is not None and state.batch_cap == 1
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    assert runner.run_channel_dream(ch).status == "error"
    state = runner.state_store.get_state("channel:papers")
    assert state is not None and state.blocked_message_id == first and state.last_message_id == 0
    client.chat.completions.create.return_value = _resp(content="done")
    assert runner.run_channel_dream(ch).last_message_id == first
    state = runner.state_store.get_state("channel:papers")
    assert state is not None and state.blocked_message_id == 0


def test_dream_retry_respects_lowered_configured_cap(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    ids = [conv.add_message("papers", "user", f"message-{i}") for i in range(5)]
    client = MagicMock()
    client.chat.completions.create.return_value = _resp(content="Done.")
    config = MemoryConfig(enabled=True, dream=DreamConfig(max_messages_per_dream=2))
    runner = DreamRunner(tmp_path, config, conv, openai_client=client)
    runner.state_store.save_state("channel:papers", last_message_id=ids[0], batch_cap=4)

    result = runner.run_channel_dream(ChannelConfig(name="papers", title="Papers"))

    assert result.status == "ok" and result.last_message_id == ids[2]
    assert runner.state_store.count_new_messages("papers", result.last_message_id) == 2


def test_dream_state_migrates_existing_table(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE memory_dream_state (scope TEXT PRIMARY KEY, last_message_id INTEGER NOT NULL DEFAULT 0, last_input_hash TEXT NOT NULL DEFAULT '', last_dream_at TEXT NOT NULL DEFAULT '', last_status TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '')"
        )
        conn.execute("INSERT INTO memory_dream_state (scope, last_message_id) VALUES ('channel:papers', 7)")
    state = MemoryDreamStateStore(db).get_state("channel:papers")
    assert state is not None and state.last_message_id == 7 and state.batch_cap == 0 and state.blocked_message_id == 0


def test_channel_dream_bounded_batch_search_backfill_and_watermark(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    conv.add_message("papers", "user", "Always note dataset sizes.")
    id2 = conv.add_message("papers", "assistant", "Will do.")
    id3 = conv.add_message("papers", "user", "Third message beyond batch cap.")

    cfg = MemoryConfig(
        enabled=True,
        dream=DreamConfig(max_messages_per_dream=2, max_steps=5, reasoning="low"),
        channels={"papers": ChannelMemoryPolicy(dream_focus="Paper evaluation criteria")},
    )
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _resp(
            tool_calls=[
                _tc("1", "search_history", {"query": "dataset"}),
                _tc("2", "memory_write", {"scope": "channel", "content": "# Papers\n- Note dataset sizes.\n"}),
                _tc("3", "unknown_tool", {}),
            ]
        ),
        _resp(content="Updated papers memory."),
    ]
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    ch = ChannelConfig(name="papers", title="Papers", system_prompt="Review papers carefully.")

    # Explicit backfill processes bounded batch (2 of 3 messages) and advances cursor to id2.
    res = runner.run_channel_dream(ch, backfill=True)
    assert res.status == "ok"
    assert res.last_message_id == id2
    assert "Note dataset sizes." in MemoryStore(tmp_path).read("channel", "papers")
    assert client.chat.completions.create.call_args_list[0].kwargs["reasoning_effort"] == "low"

    # Failed backfill must NOT wipe existing cursor (id2) back to 0!
    client.chat.completions.create.side_effect = RuntimeError("transient failure")
    failed_bf = runner.run_channel_dream(ch, backfill=True)
    assert failed_bf.status == "error"
    assert failed_bf.last_message_id == id2
    stored_state = runner.state_store.get_state("channel:papers")
    assert stored_state is not None and stored_state.last_message_id == id2

    # Next dream processes remaining message (id3) and advances cursor.
    client.chat.completions.create.side_effect = [_resp(content="No changes needed.")]
    res2 = runner.run_channel_dream(ch)
    assert res2.status == "ok"
    assert res2.last_message_id == id3

    # Subsequent dream skips with no new messages.
    assert runner.run_channel_dream(ch).status == "skipped"


def test_channel_dream_transactional_conflict_step_limit_non_dict_args_and_redaction(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    conv.add_message("health-food-sport", "user", "Ran 10km at 145bpm")
    mem_store = MemoryStore(tmp_path)
    mem_store.write("channel", "# Initial\n", "health-food-sport", allow_overwrite_index=True)

    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=2))
    health_ch = ChannelConfig(name="health-food-sport", title="Health")

    # 1. Conflict on commit: step 1 stages index + topic edit; external Obsidian edit happens before commit.
    def _stage_then_finish(*_args: object, **_kwargs: object) -> SimpleNamespace:
        if client.chat.completions.create.call_count == 1:
            return _resp(
                tool_calls=[
                    _tc("1", "memory_write", {"scope": "channel", "content": "# Staged Index\n"}),
                    _tc("2", "memory_write", {"scope": "channel", "name": "runs.md", "content": "10km\n"}),
                ]
            )
        (tmp_path / "Agents/Memory/channels/health-food-sport.md").write_text("# Obsidian Edit\n", encoding="utf-8")
        return _resp(content="Done")

    client = MagicMock()
    client.chat.completions.create.side_effect = _stage_then_finish
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    conflict = runner.run_channel_dream(health_ch)
    assert conflict.status == "conflict"
    assert conflict.last_message_id == 0
    assert "changed externally" in conflict.summary
    # Zero partial writes on disk (neither index clobbered nor runs.md created).
    assert mem_store.read("channel", "health-food-sport") == "# Obsidian Edit\n"
    assert mem_store.list_topics("channel", "health-food-sport") == []
    st = runner.state_store.get_state("channel:health-food-sport")
    assert st is not None and st.last_error == conflict.summary

    traces = conv.list_traces(channel="health-food-sport")
    assert traces
    detail = conv.get_trace(traces[0]["trace_id"])
    assert detail is not None
    assert detail["trace"]["error_summary"] == conflict.summary

    # 2. Malformed & non-dict JSON tool args + step limit reached leaves disk untouched and cursor at 0.
    bad_tc1 = SimpleNamespace(id="b1", function=SimpleNamespace(name="memory_edit", arguments="{not-json"))
    bad_tc2 = SimpleNamespace(id="b2", function=SimpleNamespace(name="memory_edit", arguments="null"))
    client.chat.completions.create.side_effect = [_resp(tool_calls=[bad_tc1]), _resp(tool_calls=[bad_tc2])]
    limit_res = runner.run_channel_dream(health_ch)
    assert limit_res.status == "error"
    assert limit_res.last_message_id == 0

    # 3. Provider exception records error without advancing cursor.
    conv.add_message("general", "user", "hello")
    client.chat.completions.create.side_effect = RuntimeError("api down")
    err_res = runner.run_channel_dream(ChannelConfig(name="general", title="General"))
    assert err_res.status == "error"
    assert "api down" in err_res.summary

    # 4. Disabled dream / disabled channel policy skips immediately.
    disabled_runner = DreamRunner(tmp_path, MemoryConfig(enabled=False), conv, openai_client=client)
    assert disabled_runner.run_channel_dream(health_ch).status == "skipped"
    assert disabled_runner.run_global_dream({"health-food-sport": health_ch}).status == "skipped"
    ch_off_cfg = MemoryConfig(enabled=True, channels={"general": ChannelMemoryPolicy(dream_enabled=False)})
    assert (
        DreamRunner(tmp_path, ch_off_cfg, conv, openai_client=client)
        .run_channel_dream(ChannelConfig(name="general", title="General"))
        .status
        == "skipped"
    )


def test_global_dream_hash_change_detection_and_scope_filtering(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    mem_store = MemoryStore(tmp_path)
    channels = {
        "life": ChannelConfig(name="life", title="Life"),
        "private": ChannelConfig(name="private", title="Private"),
    }
    cfg = MemoryConfig(
        enabled=True,
        channels={"private": ChannelMemoryPolicy(write_global=False)},
    )
    client = MagicMock()
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)

    no_elig = MemoryConfig(
        enabled=True,
        channels={
            "life": ChannelMemoryPolicy(write_global=False),
            "private": ChannelMemoryPolicy(write_global=False),
        },
    )
    assert DreamRunner(tmp_path, no_elig, conv, openai_client=client).run_global_dream(channels).status == "skipped"

    assert runner.run_global_dream(channels).status == "skipped"
    assert client.chat.completions.create.call_count == 0

    mem_store.write("channel", "User lives in Bangkok.\n", "life", allow_overwrite_index=True)
    mem_store.write("channel", "Private secret.\n", "private", allow_overwrite_index=True)

    client.chat.completions.create.side_effect = [
        _resp(tool_calls=[_tc("1", "memory_write", {"scope": "global", "content": "# Global\n- Lives in Bangkok.\n"})]),
        _resp(content="Promoted location to global memory."),
    ]
    res = runner.run_global_dream(channels)
    assert res.status == "ok"
    sent_prompt = client.chat.completions.create.call_args_list[0].kwargs["messages"][1]["content"]
    assert "Lives in Bangkok" in MemoryStore(tmp_path).read("global")
    assert "Bangkok" in sent_prompt
    assert "Private secret" not in sent_prompt

    calls_before = client.chat.completions.create.call_count
    skipped = runner.run_global_dream(channels)
    assert skipped.status == "skipped"
    assert client.chat.completions.create.call_count == calls_before

    with patch("talos.memory.dream.OpenAI") as mock_oai:
        r2 = DreamRunner(tmp_path, MemoryConfig(enabled=True, dream=DreamConfig(base_url="http://local/v1")), conv)
        r2._get_client()
    mock_oai.assert_called_once()


def test_dream_endpoint_inheritance_local_key_and_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from talos.config import AgentConfig
    from talos.memory.config import resolve_dream_endpoint

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    conv = ConversationStore(tmp_path / "talos.db")
    local_agent = AgentConfig(backend="pi", model="qwen3.8-pi", base_url="http://127.0.0.1:8000/v1")

    # Inherit both model and base_url from [agent] when [dream] omits them.
    r_inherit = DreamRunner(tmp_path, MemoryConfig(enabled=True), conv, agent_cfg=local_agent)
    assert resolve_dream_endpoint(r_inherit.memory_cfg.dream, local_agent) == ("qwen3.8-pi", "http://127.0.0.1:8000/v1")
    with patch("talos.memory.dream.OpenAI") as mock_oai:
        r_inherit._get_client()
    mock_oai.assert_called_once_with(base_url="http://127.0.0.1:8000/v1", api_key="not-needed")

    # Explicit dream.model without dream.base_url uses OpenAI cloud (does not inherit local base_url).
    r_cloud = DreamRunner(
        tmp_path,
        MemoryConfig(enabled=True, dream=DreamConfig(model="gpt-4o")),
        conv,
        agent_cfg=local_agent,
    )
    assert resolve_dream_endpoint(r_cloud.memory_cfg.dream, local_agent) == ("gpt-4o", None)
    with patch("talos.memory.dream.OpenAI") as mock_oai:
        r_cloud._get_client()
    mock_oai.assert_called_once_with(base_url=None, api_key=None)

    # Local dream run records backend="local" and inherited model on the trace.
    conv.add_message("papers", "user", "Prefer local dreaming")
    client = MagicMock()
    client.chat.completions.create.return_value = _resp("Done")
    r_trace = DreamRunner(
        tmp_path,
        MemoryConfig(enabled=True, dream=DreamConfig(min_new_messages=1)),
        conv,
        openai_client=client,
        agent_cfg=local_agent,
    )
    res = r_trace.run_channel_dream(ChannelConfig(name="papers", title="Papers"))
    assert res.status == "ok"
    assert client.chat.completions.create.call_args.kwargs["model"] == "qwen3.8-pi"
    traces = conv.list_traces(channel="papers")
    assert traces[0]["backend"] == "local"
    assert traces[0]["model"] == "qwen3.8-pi"


def test_dream_final_step_wrapup_tool_logs_and_event_timestamps(tmp_path: Path) -> None:
    conv = ConversationStore(tmp_path / "talos.db")
    conv.add_message("papers", "user", "Prefer reproducible benchmarks.")

    cfg = MemoryConfig(enabled=True, dream=DreamConfig(max_steps=3))
    seen_tools: list[list[str]] = []
    seen_last_roles: list[tuple[str, str]] = []

    def _step(**kwargs: Any) -> SimpleNamespace:
        tools = kwargs.get("tools") or []
        messages = kwargs["messages"]
        seen_tools.append([t["function"]["name"] for t in tools])
        seen_last_roles.append((messages[-1]["role"], str(messages[-1].get("content", ""))))
        if len(seen_tools) == 1:
            return _resp(
                tool_calls=[
                    _tc("1", "search_history", {"query": "benchmarks"}),
                    _tc("2", "unknown_tool", {}),
                ]
            )
        if len(seen_tools) == 2:
            return _resp(
                tool_calls=[
                    _tc("3", "memory_write", {"scope": "channel", "content": "# Papers\n- Reproducible benchmarks.\n"}),
                ]
            )
        return _resp(content="Dream wrapped up cleanly.")

    client = MagicMock()
    client.chat.completions.create.side_effect = _step
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)
    res = runner.run_channel_dream(ChannelConfig(name="papers", title="Papers"))

    assert res.status == "ok"
    assert "search_history" in seen_tools[0]
    assert "search_history" not in seen_tools[1]
    assert "Approaching step limit:" in seen_last_roles[1][1]
    assert seen_tools[2] == []
    assert seen_last_roles[2][0] == "user"
    assert "Final step:" in seen_last_roles[2][1]
    assert "Reproducible benchmarks." in MemoryStore(tmp_path).read("channel", "papers")

    traces = conv.list_traces(channel="papers")
    detail = conv.get_trace(traces[0]["trace_id"])
    assert detail is not None
    tool_logs = detail["tool_logs"]
    assert [t["tool_name"] for t in tool_logs] == ["search_history", "unknown_tool", "memory_write"]
    assert tool_logs[0]["is_error"] == 0 and tool_logs[0]["duration_ms"] >= 0
    assert tool_logs[1]["is_error"] == 1 and "Unknown tool" in tool_logs[1]["result_preview"]
    assert tool_logs[2]["is_error"] == 0
    assert all("." in ev["created_at"] for ev in detail["events"])
