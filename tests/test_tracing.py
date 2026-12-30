from __future__ import annotations

import json
from pathlib import Path

import pytest

from talos.config import LoggingConfig, load_config


def test_suppressed_heartbeat_records_error_without_health_content(tmp_path: Path, operational_prompts) -> None:
    from unittest.mock import patch

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    operational_prompts(tmp_path, "Agents/Channels")
    store = ConversationStore(tmp_path / "db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))
    runner = AgentRunner(AgentConfig(), store)
    with patch.object(runner, "_run_openai", side_effect=["private health detail [SILENT]", "[SILENT]"]):
        assert runner.run_heartbeat(sandbox, "check") is None
        assert runner.run_heartbeat(sandbox, "check") is None
    traces = store.list_traces(channel="health-food-sport")
    assert traces[0]["status"] == "completed"
    assert traces[1]["status"] == "error"
    assert "private health detail" not in traces[1]["error_summary"]


def test_logging_config_defaults_and_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    assert load_config(cfg_path).logging == LoggingConfig()

    cfg_path.write_text('[logging]\ntrace_retention_days = 14\npi_session_dir = "pi-sessions"\nopenai_store = true\n')
    loaded = load_config(cfg_path).logging
    assert loaded == LoggingConfig(
        trace_retention_days=14,
        pi_session_dir="pi-sessions",
        openai_store=True,
    )

    for bad, msg in [
        ("[logging]\ntrace_retention_days = true\n", "trace_retention_days"),
        ('[logging]\npi_session_dir = " "\n', "pi_session_dir"),
        ('[logging]\nopenai_store = "yes"\n', "openai_store"),
    ]:
        cfg_path.write_text(bad)
        with pytest.raises(ValueError, match=msg):
            load_config(cfg_path)


def test_tracing_sanitization_redaction_and_openai_telemetry() -> None:
    from types import SimpleNamespace

    from talos.tracing import current_trace_id, extract_openai_telemetry, trace_scope

    assert current_trace_id() is None
    with trace_scope("tr-1"):
        assert current_trace_id() == "tr-1"
    assert current_trace_id() is None

    response = SimpleNamespace(
        id="resp_123",
        status="incomplete",
        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=20,
            total_tokens=30,
            input_tokens_details=SimpleNamespace(cached_tokens=4),
            output_tokens_details=SimpleNamespace(reasoning_tokens=12),
        ),
        output=[
            SimpleNamespace(type="message", content=[]),
            SimpleNamespace(type="reasoning", summary=[SimpleNamespace(text="Plan step 1"), SimpleNamespace(text=" ")]),
        ],
    )
    tel = extract_openai_telemetry(response)
    assert tel == {
        "response_id": "resp_123",
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {
            "input_tokens": 10,
            "output_tokens": 20,
            "total_tokens": 30,
            "cached_tokens": 4,
            "reasoning_tokens": 12,
        },
        "reasoning_summary": "Plan step 1",
    }
    assert extract_openai_telemetry(SimpleNamespace()) == {}


def test_conversation_store_traces_migration_isolation_and_pruning(tmp_path: Path) -> None:
    import os
    import sqlite3
    from unittest.mock import patch

    from talos.conversation_store import ConversationStore

    # Read-only on missing DB raises FileNotFoundError without creating file
    missing = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        ConversationStore(missing, read_only=True)
    assert not missing.exists()

    # Migration from legacy DB lacking trace_id/is_error/duration_ms
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE tool_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, tool_name TEXT, args_json TEXT, result_preview TEXT, created_at TEXT);
        CREATE TABLE model_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, backend TEXT, model TEXT, purpose TEXT, request_json TEXT, response_text TEXT, status TEXT, duration_seconds REAL, created_at TEXT);
        """
    )
    conn.close()

    store = ConversationStore(legacy_db)
    store.start_trace("tr-a", "papers", "turn", "pi", "qwen")
    store.log_trace_events("tr-a", [])
    store.log_trace_events("tr-a", [(1, "user_prompt", {"text": "hi"}), (2, "thinking", {"text": "hmm"})])
    store.log_model_call("papers", "pi", "qwen", "pi_turn", {"prompt": "hi"}, "ok", "completed", 1.2, trace_id="tr-a")
    store.log_tool_call(
        "papers", "read_file", '{"path":"a"}', "content", trace_id="tr-a", is_error=True, duration_ms=5.5
    )
    store.finish_trace("tr-a", "completed", 1.5, session_path="/data/sessions/a.jsonl")

    # Read-only inspection works and returns full correlated trace
    ro_store = ConversationStore(legacy_db, read_only=True)
    listed = ro_store.list_traces(channel="papers", status="completed", backend="pi", since_ts=0.0, limit=10)
    assert len(listed) == 1 and listed[0]["trace_id"] == "tr-a"
    assert ro_store.list_traces() == listed
    detail = ro_store.get_trace("tr-a")
    assert detail is not None and len(detail["events"]) == 2 and len(detail["model_calls"]) == 1
    assert detail["tool_logs"][0]["is_error"] == 1
    assert ro_store.get_trace("unknown") is None

    # sqlite3.Error isolation never raises
    with patch.object(store, "_connect", side_effect=sqlite3.OperationalError("locked")):
        store.start_trace("tr-b", "papers", "turn", "pi", "qwen")
        store.finish_trace("tr-b", "error", 0.1, error_summary="boom")
        store.log_trace_events("tr-b", [(1, "x", {})])
        store.log_model_call("papers", "pi", "qwen", "p", {}, "r", "err", 0.1)
        store.log_tool_call("papers", "t", "{}", "r")

    # Prune with days <= 0 is a no-op
    assert store.prune_traces(0) == {
        "traces": 0,
        "trace_events": 0,
        "model_calls": 0,
        "tool_logs": 0,
        "session_files": 0,
    }

    # Backdate tr-a and create old + new .jsonl files in session_dir
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    old_sess = sess_dir / "old.jsonl"
    new_sess = sess_dir / "new.jsonl"
    old_sess.write_text("{}\n")
    new_sess.write_text("{}\n")
    old_mtime = 1000.0
    os.utime(old_sess, (old_mtime, old_mtime))
    with store._connect() as c:
        c.execute("UPDATE traces SET created_ts = 1000.0 WHERE trace_id = 'tr-a'")

    dry = store.prune_traces(30, dry_run=True, session_dir=sess_dir)
    assert dry == {"traces": 1, "trace_events": 2, "model_calls": 1, "tool_logs": 1, "session_files": 1}
    assert old_sess.exists() and store.get_trace("tr-a") is not None

    real = store.prune_traces(30, dry_run=False, session_dir=sess_dir)
    assert real == dry
    assert not old_sess.exists() and new_sess.exists() and store.get_trace("tr-a") is None
    assert store.prune_traces(30, session_dir=sess_dir) == {
        "traces": 0,
        "trace_events": 0,
        "model_calls": 0,
        "tool_logs": 0,
        "session_files": 0,
    }


def test_pi_local_session_dir_and_timeout_decoding(tmp_path: Path) -> None:
    import subprocess
    from unittest.mock import patch

    from talos.backends.pi_local import run_pi

    sess_dir = tmp_path / "pi-sessions"

    def capture(command, **kwargs):
        assert "--session-dir" in command
        assert str(sess_dir) in command
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch("talos.backends.pi_local.subprocess.run", side_effect=capture):
        run_pi(
            tmp_path,
            "hi",
            [],
            lambda *_: "ok",
            max_steps=1,
            base_url="http://localhost:8000/v1",
            model="qwen",
            system_prompt="sys",
            session_dir=sess_dir,
        )
    assert sess_dir.is_dir()

    # Unwritable session_dir falls back to --no-session
    file_blocker = tmp_path / "not-a-dir"
    file_blocker.write_text("x")

    def capture_fallback(command, **kwargs):
        assert "--no-session" in command
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch("talos.backends.pi_local.subprocess.run", side_effect=capture_fallback):
        run_pi(
            tmp_path,
            "hi",
            [],
            lambda *_: "ok",
            max_steps=1,
            base_url="http://localhost:8000/v1",
            model="qwen",
            system_prompt="sys",
            session_dir=file_blocker,
        )

    # TimeoutExpired decodes bytes stdout/stderr
    exc = subprocess.TimeoutExpired(cmd=["pi"], timeout=1, output=b'{"type":"session","id":"s1"}\n', stderr=b"err")
    with patch("talos.backends.pi_local.subprocess.run", side_effect=exc):
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            run_pi(
                tmp_path,
                "hi",
                [],
                lambda *_: "ok",
                max_steps=1,
                base_url="http://localhost:8000/v1",
                model="qwen",
                system_prompt="sys",
            )
    assert caught.value.stdout == b'{"type":"session","id":"s1"}\n'
    assert caught.value.stderr == b"err"


def test_pi_backend_and_agent_runner_trace_events(tmp_path: Path) -> None:
    import json
    import subprocess
    from unittest.mock import patch

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, LoggingConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    sess_file = sess_dir / "2026-11-17_s1.jsonl"
    sess_file.write_text("{}\n")

    store = ConversationStore(tmp_path / "db")
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="qwen"),
        store,
        logging_cfg=LoggingConfig(pi_session_dir=str(sess_dir)),
    )
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))

    events = [
        {"type": "session", "id": "s1"},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read_file", "args": {"path": "missing.md"}},
        {
            "type": "tool_execution_end",
            "toolCallId": "c1",
            "toolName": "read_file",
            "result": "Error: missing",
            "isError": True,
        },
        {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read_file", "args": {"path": "found.md"}},
        {"type": "tool_execution_end", "toolCallId": "c2", "toolName": "read_file", "result": "ok", "isError": False},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "usage": {"input": 10, "output": 5},
                "content": [
                    {"type": "thinking", "thinking": "Check fallback"},
                    {"type": "toolCall", "id": "c1", "name": "read_file", "arguments": {"path": "missing.md"}},
                    {"type": "text", "text": "Done."},
                ],
            },
        },
    ]
    stdout = "\n".join(json.dumps(e) for e in events) + "\n{truncated"
    with patch(
        "talos.backends.pi_local.run_pi",
        return_value=subprocess.CompletedProcess([], 0, stdout, "Bearer secret_tok_12345"),
    ):
        assert runner.run_turn(sandbox, "hello") == "Done."

    traces = store.list_traces(channel="general")
    assert len(traces) == 1
    assert traces[0]["status"] == "completed"
    assert traces[0]["session_path"] == str(sess_file)
    detail = store.get_trace(traces[0]["trace_id"])
    assert detail is not None
    kinds = [e["kind"] for e in detail["events"]]
    assert (
        "user_prompt" in kinds and "pi_tool_execution_end" in kinds and "pi_message_end" in kinds and "stderr" in kinds
    )
    stderr_ev = next(e for e in detail["events"] if e["kind"] == "stderr")
    assert "secret_tok_12345" in stderr_ev["payload"]["text"]

    # TimeoutExpired preserves partial events in trace
    timeout_exc = subprocess.TimeoutExpired(
        cmd=["pi"], timeout=10, output=json.dumps(events[1]) + "\n", stderr="timed out"
    )
    with patch("talos.backends.pi_local.run_pi", side_effect=timeout_exc):
        reply = runner.run_heartbeat(sandbox, "check")
    assert reply is not None and "timed out" in reply.lower()
    assert "unresolved" in reply
    hb_traces = store.list_traces(channel="general", limit=5)
    assert len(hb_traces) == 2
    hb_detail = store.get_trace(hb_traces[0]["trace_id"])
    assert hb_detail is not None and any(e["kind"] == "pi_tool_execution_start" for e in hb_detail["events"])
    assert any(e["kind"] == "pi_timeout_diagnostics" for e in hb_detail["events"])


def test_openai_responses_error_telemetry(tmp_path: Path, operational_prompts) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, LoggingConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    operational_prompts(tmp_path, "Agents/Channels")

    store = ConversationStore(tmp_path / "db")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="papers", title="Papers", zotero_group_id="1"),
    )

    # OpenAIBackend Responses API incomplete error still logs telemetry
    resp_client = MagicMock()
    resp_client.responses.create.return_value = SimpleNamespace(
        id="resp_fail",
        status="incomplete",
        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
        output=[],
        output_text="",
    )
    resp_runner = AgentRunner(
        AgentConfig(backend="openai", model="gpt-6.1-terra"),
        store,
        openai_client=resp_client,
        logging_cfg=LoggingConfig(openai_store=True),
    )
    with pytest.raises(RuntimeError, match="did not complete"):
        resp_runner.run_turn(sandbox, "fail")
    t_resp = store.list_traces(status="error")[0]
    d_resp = store.get_trace(t_resp["trace_id"])
    assert d_resp is not None and d_resp["model_calls"][0]["status"] == "error"
    assert resp_client.responses.create.call_args.kwargs["store"] is True


def test_talos_traces_cli_list_show_and_prune(tmp_path: Path) -> None:
    import json

    from typer.testing import CliRunner

    from talos.cli import app
    from talos.conversation_store import ConversationStore

    runner = CliRunner()
    missing_db = tmp_path / "missing.db"
    res_missing = runner.invoke(app, ["traces", "list", "--db", str(missing_db)])
    assert res_missing.exit_code == 1 and not missing_db.exists()

    db_path = tmp_path / "talos.db"
    sess_dir = tmp_path / "pi-sessions"
    sess_dir.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'timezone = "Asia/Bangkok"\n[storage]\ndb_path = "{db_path}"\n[logging]\npi_session_dir = "{sess_dir}"\ntrace_retention_days = 30\n'
    )

    store = ConversationStore(db_path)
    # Empty list --json -> []
    res_empty = runner.invoke(app, ["traces", "list", "--config", str(cfg_path), "--json"])
    assert res_empty.exit_code == 0 and json.loads(res_empty.stdout) == []
    assert runner.invoke(app, ["traces", "list", "--config", str(cfg_path)]).exit_code == 0

    # Invalid --since
    res_bad_since = runner.invoke(app, ["traces", "list", "--config", str(cfg_path), "--since", "bad"])
    assert res_bad_since.exit_code == 1

    # Populate a trace with events, model_call, tool_log, and session_path
    store.start_trace("tr-cli-1", "papers", "turn", "pi", "qwen")
    store.log_trace_events("tr-cli-1", [(1, "user_prompt", {"text": "x" * 500})])
    store.log_model_call(
        "papers", "pi", "qwen", "pi_turn", {"prompt": "hi"}, "done", "completed", 0.5, trace_id="tr-cli-1"
    )
    store.log_tool_call("papers", "read_file", "{}", "ok", trace_id="tr-cli-1", is_error=True, duration_ms=2.0)
    store.finish_trace("tr-cli-1", "error", 0.7, error_summary="boom", session_path=str(sess_dir / "s.jsonl"))

    res_list = runner.invoke(app, ["traces", "list", "--config", str(cfg_path), "--status", "error", "--since", "1h"])
    assert res_list.exit_code == 0 and "tr-cli-1" in res_list.stdout and "boom" in res_list.stdout

    res_iso = runner.invoke(
        app, ["traces", "list", "--config", str(cfg_path), "--since", "2020-01-01T00:00:00", "--json"]
    )
    assert res_iso.exit_code == 0 and len(json.loads(res_iso.stdout)) == 1

    res_show_text = runner.invoke(app, ["traces", "show", "tr-cli-1", "--config", str(cfg_path), "--full"])
    assert (
        res_show_text.exit_code == 0
        and "tr-cli-1" in res_show_text.stdout
        and "ERROR read_file" in res_show_text.stdout
    )

    res_show_json = runner.invoke(app, ["traces", "show", "tr-cli-1", "--config", str(cfg_path), "--json"])
    assert res_show_json.exit_code == 0 and json.loads(res_show_json.stdout)["trace"]["trace_id"] == "tr-cli-1"

    res_show_missing = runner.invoke(app, ["traces", "show", "nope", "--config", str(cfg_path)])
    assert res_show_missing.exit_code == 1

    res_prune_dry = runner.invoke(app, ["traces", "prune", "--config", str(cfg_path), "--dry-run", "--json"])
    assert res_prune_dry.exit_code == 0 and json.loads(res_prune_dry.stdout)["traces"] == 0

    res_prune = runner.invoke(app, ["traces", "prune", "--config", str(cfg_path), "--days", "30"])
    assert res_prune.exit_code == 0 and "Pruned 0 traces" in res_prune.stdout


def test_tracing_remaining_edge_cases(tmp_path: Path) -> None:
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from typer.testing import CliRunner

    from talos.agent import AgentRunner
    from talos.backends.mcp_broker import ToolBroker
    from talos.backends.openai import OpenAIBackend
    from talos.backends.pi import _collect_pi_trace_events, _find_session_file, _parse_pi_events
    from talos.cli import app
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.tracing import extract_openai_telemetry
    from talos.vault import VaultSandbox

    # extract_openai_telemetry with empty usage object
    assert extract_openai_telemetry(SimpleNamespace(usage=SimpleNamespace())) == {}

    # _parse_pi_events blank line + non-dict JSON
    assert _parse_pi_events('\n[]\n{"type":"session","id":"s1"}\n') == [{"type": "session", "id": "s1"}]

    # _collect_pi_trace_events with non-assistant message_end
    evs, _ = _collect_pi_trace_events([{"type": "message_end", "message": {"role": "user"}}], "")
    assert evs == []

    # _find_session_file branches: missing dir, missing session_id, match
    assert _find_session_file(tmp_path / "missing", "s1") == ""
    sdir = tmp_path / "sdir"
    sdir.mkdir()
    assert _find_session_file(sdir, "") == ""
    f = sdir / "2026_s1.jsonl"
    f.write_text("{}\n")
    assert _find_session_file(sdir, "s1") == str(f)
    assert _find_session_file(sdir, "missing-id") == ""

    # ToolBroker on_reject + PiBackend on_reject
    rejected: list[tuple[str, object, str]] = []
    broker = ToolBroker(
        tmp_path / "m.sock", [], lambda *_: "ok", max_steps=1, on_reject=lambda n, a, r: rejected.append((n, a, r))
    )
    assert broker.dispatch({"op": "call", "name": "nope", "arguments": {}})["isError"] is True
    assert rejected == [("nope", {}, "Tool not available")]

    store = ConversationStore(tmp_path / "db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="g", title="G"))

    # Direct OpenAIBackend without trace_scope + Responses API exception
    bad_resp_client = MagicMock()
    bad_resp_client.responses.create.side_effect = RuntimeError("resp down")
    direct_resp = OpenAIBackend(
        AgentConfig(backend="openai", model="qwen"),
        store,
        lambda: bad_resp_client,
        lambda _sb: [],
        lambda _sb, _p: b"",
        lambda _sb: "",
        lambda *_a, **_kw: "",
    )
    with pytest.raises(RuntimeError, match="resp down"):
        direct_resp.run(sandbox, "sys", [], "hi", 1)

    # AgentRunner.run_heartbeat exception path
    hb_runner = AgentRunner(AgentConfig(backend="openai", model="qwen"), store, openai_client=bad_resp_client)
    with pytest.raises(RuntimeError, match="resp down"):
        hb_runner.run_heartbeat(sandbox, "ping")

    # PiBackend on_reject invoked via run_pi mock
    pi_runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="qwen"), store)

    def fake_run_pi(*args, **kwargs):
        kwargs["on_reject"]("bad_tool", {}, "Tool not available")
        return subprocess.CompletedProcess(
            [],
            0,
            '{"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"ok"}]}}',
            "",
        )

    with patch("talos.backends.pi_local.run_pi", side_effect=fake_run_pi):
        assert pi_runner.run_turn(sandbox, "hi") == "ok"

    # CLI show without session_path/error_summary and list with TZ-aware ISO --since
    store.start_trace("tr-plain", "g", "turn", "pi", "qwen")
    store.finish_trace("tr-plain", "completed", 0.2)
    cli_runner = CliRunner()
    assert cli_runner.invoke(app, ["traces", "show", "tr-plain", "--db", str(tmp_path / "db")]).exit_code == 0
    assert (
        cli_runner.invoke(
            app, ["traces", "list", "--db", str(tmp_path / "db"), "--since", "2020-01-01T00:00:00+00:00"]
        ).exit_code
        == 0
    )

    # prune_traces on empty session_dir
    empty_sdir = tmp_path / "empty_sdir"
    empty_sdir.mkdir()
    assert store.prune_traces(30, session_dir=empty_sdir)["session_files"] == 0
    assert store.prune_traces(30)["traces"] == 0

    # Invalid CLI --limit / --days, dry-run on missing DB, and legacy DB read-only safety
    assert cli_runner.invoke(app, ["traces", "list", "--db", str(tmp_path / "db"), "--limit", "0"]).exit_code == 1
    assert cli_runner.invoke(app, ["traces", "prune", "--db", str(tmp_path / "db"), "--days", "0"]).exit_code == 1
    assert cli_runner.invoke(app, ["traces", "prune", "--db", str(tmp_path / "nope.db"), "--dry-run"]).exit_code == 1

    import sqlite3

    no_traces_db = tmp_path / "no_traces.db"
    sqlite3.connect(no_traces_db).close()
    ro_legacy = ConversationStore(no_traces_db, read_only=True)
    assert ro_legacy.list_traces() == []
    assert ro_legacy.get_trace("x") is None
    assert ro_legacy.prune_traces(30)["traces"] == 0

    from talos.tracing import mark_trace_outcome, trace_scope

    mark_trace_outcome("error", "ignored outside scope")
    with trace_scope("tr-keep-err") as st:
        assert st is not None
        mark_trace_outcome("step_limit")
        mark_trace_outcome("error", "boom")
        mark_trace_outcome("completed", "")
        assert st.status == "error" and st.error_summary == "boom"

    # CLI show with system_prompt in model_calls & prune with pi_session_dir + broken symlink
    store.start_trace("tr-sp", "g", "turn", "openai", "qwen")
    store.log_model_call(
        "g", "openai", "qwen", "openai_turn", {"system_prompt": "Be helpful."}, "ok", "completed", 0.1, trace_id="tr-sp"
    )
    store.finish_trace("tr-sp", "completed", 0.1)
    assert cli_runner.invoke(app, ["traces", "show", "tr-sp", "--db", str(tmp_path / "db")]).exit_code == 0

    broken_dir = tmp_path / "broken_sess"
    broken_dir.mkdir()
    (broken_dir / "broken.jsonl").symlink_to(tmp_path / "does_not_exist")
    assert store.prune_traces(30, session_dir=broken_dir)["session_files"] == 0
    cfg_with_sess = tmp_path / "cfg_sess.toml"
    cfg_with_sess.write_text(f'[storage]\ndb_path = "{tmp_path / "db"}"\n[logging]\npi_session_dir = "{broken_dir}"\n')
    assert cli_runner.invoke(app, ["traces", "prune", "--config", str(cfg_with_sess), "--dry-run"]).exit_code == 0
    assert cli_runner.invoke(app, ["traces", "prune", "--db", str(tmp_path / "db"), "--days", "30"]).exit_code == 0


def test_health_trace_includes_context_in_persistent_logs(tmp_path):
    from talos.conversation_store import ConversationStore
    from talos.tracing import trace_scope

    store = ConversationStore(tmp_path / "db.sqlite")
    store.start_trace("health-test", "health-food-sport", "turn", "pi", "local")
    secret = "distinctive health context 12.34"
    with trace_scope("health-test"):
        store.log_trace_events("health-test", [(1, "final_reply", {"text": secret})])
        store.log_tool_call("health-food-sport", "read_file", secret, secret)
        store.log_model_call("health-food-sport", "pi", "local", "pi_turn", {"prompt": secret}, secret, "completed", 1)
        store.finish_trace("health-test", "error", 1, error_summary=secret)
    detail = store.get_trace("health-test")
    assert detail is not None
    assert secret in json.dumps(detail)


def test_health_pi_turn_uses_configured_session_directory(tmp_path):
    import subprocess
    from unittest.mock import patch

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, LoggingConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    store = ConversationStore(tmp_path / "db.sqlite")
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        store,
        logging_cfg=LoggingConfig(pi_session_dir=str(tmp_path / "sessions")),
    )
    secret = "unique health reading 12.34"
    events = [
        {"type": "tool_execution_end", "toolName": "health_overview", "result": secret, "isError": False},
        {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": secret}]},
        },
    ]
    process = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
    health = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))
    with (
        patch("talos.backends.pi_local.run_pi", return_value=process) as run,
        patch.object(runner, "_runtime_context", return_value=secret),
    ):
        assert runner.run_turn(health, "hello") == secret
    assert run.call_args.kwargs["session_dir"] == tmp_path / "sessions"
    trace_id = store.list_traces(channel="health-food-sport")[0]["trace_id"]
    assert secret in json.dumps(store.get_trace(trace_id))


def test_health_context_logged_by_openai_backend(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    secret = "unique health context 98.76"
    store = ConversationStore(tmp_path / "db.sqlite")
    client = MagicMock()
    response_call = SimpleNamespace(type="function_call", name="health_overview", arguments="{}", call_id="call")
    client.responses.create.side_effect = [
        SimpleNamespace(status="completed", output=[response_call], output_text=""),
        SimpleNamespace(status="completed", output=[], output_text=secret),
    ]
    runner = AgentRunner(AgentConfig(backend="openai", model="local"), store, openai_client=client)
    health = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))

    with patch("talos.health.overview.health_overview", return_value=secret):
        assert runner.run_turn(health, "hello") == secret
    trace_id = store.list_traces(channel="health-food-sport")[0]["trace_id"]
    assert secret in json.dumps(store.get_trace(trace_id))


def test_configure_logging_json_trace_correlation_and_noise_suppression(monkeypatch) -> None:
    import io
    import json
    import logging

    from talos.tracing import _NOISY_LOGGERS, configure_logging, trace_scope

    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    orig_noisy = {name: logging.getLogger(name).level for name in _NOISY_LOGGERS}
    try:
        buf = io.StringIO()
        configure_logging("INFO", stream=buf)
        assert root.level == logging.INFO
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("telegram.ext").level == logging.WARNING

        test_logger = logging.getLogger("talos.test_structured")
        test_logger.info("outside trace")
        with trace_scope("trace-abc123"):
            test_logger.info("inside trace")
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                test_logger.exception("failed op")

        lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
        assert len(lines) == 3
        assert lines[0]["level"] == "INFO"
        assert lines[0]["message"] == "outside trace"
        assert "trace_id" not in lines[0]
        assert lines[1]["trace_id"] == "trace-abc123"
        assert lines[2]["trace_id"] == "trace-abc123"
        assert "RuntimeError: boom" in lines[2]["exception"]

        # Standard WARN alias is accepted.
        buf_warn = io.StringIO()
        configure_logging("WARN", stream=buf_warn)
        assert root.level == logging.WARNING

        # Invalid env level falls back to INFO and logs a warning.
        buf2 = io.StringIO()
        monkeypatch.setenv("TALOS_LOG_LEVEL", "NOT_A_LEVEL")
        configure_logging(stream=buf2)
        assert root.level == logging.INFO
        warn_record = json.loads(buf2.getvalue().strip().splitlines()[0])
        assert warn_record["level"] == "WARNING"
        assert "NOT_A_LEVEL" in warn_record["message"]

        # DEBUG level un-clamps third-party loggers.
        buf3 = io.StringIO()
        configure_logging("DEBUG", stream=buf3)
        assert root.level == logging.DEBUG
        assert logging.getLogger("httpx").level == logging.DEBUG
    finally:
        root.handlers = orig_handlers
        root.setLevel(orig_level)
        for name, level in orig_noisy.items():
            logging.getLogger(name).setLevel(level)
