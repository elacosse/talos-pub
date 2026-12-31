import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from talos.conversation_store import ConversationStore
from talos.improvements import get_channel_messages, get_trace_detail
from talos.tracing import trace_scope


def test_pi_invalid_utf8_is_logged_without_being_called_configuration_error(tmp_path: Path) -> None:
    import base64

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.vault import VaultSandbox

    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))
    raw = b"valid\xe2\x28invalid"
    with patch("talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, raw, b"stderr")):
        reply = runner.run_turn(sandbox, "hello")
    assert "utf-8" in reply.lower() and "configuration" not in reply.lower()
    detail = store.get_trace(store.list_traces(channel="health-food-sport")[0]["trace_id"])
    assert detail is not None
    payload = next(event["payload"] for event in detail["events"] if event["kind"] == "pi_decode_error")
    assert base64.b64decode(payload["stdout_base64"]) == raw
    assert base64.b64decode(payload["stderr_base64"]) == b"stderr"


def test_pi_timeout_preserves_partial_bytes(tmp_path: Path) -> None:
    import base64

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.vault import VaultSandbox

    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    error = subprocess.TimeoutExpired("pi", 1, output=b"\xe2\x28", stderr=b"problem")
    with patch("talos.backends.pi_local.run_pi", side_effect=error):
        assert "timed out" in runner.run_turn(sandbox, "hello").lower()
    detail = store.get_trace(store.list_traces(channel="test")[0]["trace_id"])
    assert detail is not None
    payload = next(event["payload"] for event in detail["events"] if event["kind"] == "pi_timeout_output")
    assert base64.b64decode(payload["stdout_base64"]) == b"\xe2\x28"


def test_model_trace_snapshots_nested_sdk_values() -> None:
    from talos.tracing import record_model_event

    events = []
    request = {"items": [SimpleNamespace(value=Path("/tmp/example"))]}
    record_model_event(events, lambda: 1, "model_request", request)
    request["items"].clear()
    assert events[0][2] == {"items": [{"value": "/tmp/example"}]}


def test_dream_records_each_model_request_and_complete_response(tmp_path: Path) -> None:
    from talos.config import ChannelConfig
    from talos.memory.config import DreamConfig, MemoryConfig
    from talos.memory.dream import DreamRunner

    store = ConversationStore(tmp_path / "history.db")
    store.add_message("health-food-sport", "user", "A message")
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Done", tool_calls=None))])
    response.model_dump = lambda: {"usage": {"total_tokens": 123}, "output": "Done"}
    client = MagicMock()
    client.chat.completions.create.return_value = response
    runner = DreamRunner(tmp_path, MemoryConfig(enabled=True, dream=DreamConfig()), store, openai_client=client)
    assert (
        runner.run_channel_dream(ChannelConfig(name="health-food-sport", title="Health"), backfill=True).status == "ok"
    )
    detail = store.get_trace(store.list_traces(channel="health-food-sport")[0]["trace_id"])
    assert detail is not None
    events = detail["events"]
    assert any(e["kind"] == "model_request" and e["payload"]["messages"] for e in events)
    assert any(e["kind"] == "model_response" and e["payload"]["usage"]["total_tokens"] == 123 for e in events)


def test_full_logging_is_identical_for_health_and_other_channels(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "history.db")
    value = "token=private " + "é" * 40000
    for channel in ("health-food-sport", "other"):
        store.start_trace(channel, channel, "turn", "pi", "model")
        with trace_scope(channel):
            store.log_tool_call(channel, "read_file", value, value)
            store.log_model_call(channel, "pi", "model", "turn", {"data": value}, value, "error", 1)
            store.log_trace_events(channel, [(1, "event", {"data": value})])
            store.finish_trace(channel, "error", 1, error_summary=value)
        store.add_message(channel, "assistant", value)
        detail = store.get_trace(channel)
        assert detail is not None
        assert detail["trace"]["error_summary"] == value
        assert detail["tool_logs"][0]["result_preview"] == value
        assert json.loads(detail["model_calls"][0]["request_json"])["data"] == value
        assert detail["events"][0]["payload"]["data"] == value
        assert get_channel_messages(store, channel)["messages"][0]["content"] == value
        assert value not in get_trace_detail(store, channel)
