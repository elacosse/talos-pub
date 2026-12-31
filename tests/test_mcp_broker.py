import json
import os
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from talos.backends.mcp_broker import ToolBroker


@pytest.fixture
def socket_path() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mcp-") as directory:
        yield Path(directory) / "broker.sock"


def request(path: Path, obj: object) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect(str(path))
        conn.sendall(json.dumps(obj).encode() + b"\n")
        with conn.makefile("rb") as stream:
            return json.loads(stream.readline())


def test_broker_scopes_calls_and_counts_steps(socket_path: Path) -> None:
    path = socket_path
    calls = []

    def execute(name: str, args: dict[str, Any]) -> str:
        calls.append((name, args))
        return "file content"

    specs = [{"name": "read_file", "inputSchema": {"type": "object"}}]
    with ToolBroker(path, specs, execute, max_steps=1):
        assert os.stat(path).st_mode & 0o777 == 0o600
        assert request(path, {"op": "list"})["tools"] == specs
        assert request(path, {"op": "call", "name": "write_file", "arguments": {}})["isError"]
        assert (
            request(path, {"op": "call", "name": "read_file", "arguments": {"rel_path": "ok"}})["text"]
            == "file content"
        )
        assert request(path, {"op": "call", "name": "read_file", "arguments": {}})["isError"]
    assert calls == [("read_file", {"rel_path": "ok"})]
    assert not path.exists()


def test_broker_reports_tool_error(socket_path: Path) -> None:
    path = socket_path
    with ToolBroker(path, [{"name": "read_file", "inputSchema": {}}], lambda *_: "Error: denied", max_steps=2):
        assert request(path, {"op": "call", "name": "read_file", "arguments": {}})["isError"]


def test_broker_uses_talos_vault_permissions(socket_path: Path, tmp_path: Path) -> None:
    from talos.agent import ConversationStore, execute_tool
    from talos.config import ChannelConfig, VaultConfig
    from talos.vault import VaultSandbox

    root = tmp_path / "vault"
    root.mkdir()
    (root / "visible.txt").write_text("visible")
    (root / "Private").mkdir()
    (root / "Private" / "secret.txt").write_text("private")
    sandbox = VaultSandbox(VaultConfig(path=root, ignore_folders=["Private"]), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "talos.db")
    specs = [{"name": name, "inputSchema": {}} for name in ("read_file", "write_file")]
    with ToolBroker(socket_path, specs, lambda name, args: execute_tool(sandbox, store, name, args), max_steps=5):
        assert (
            request(socket_path, {"op": "call", "name": "read_file", "arguments": {"rel_path": "visible.txt"}})["text"]
            == "visible"
        )
        denied = request(
            socket_path, {"op": "call", "name": "read_file", "arguments": {"rel_path": "Private/secret.txt"}}
        )
        assert denied["isError"] is True
        denied = request(
            socket_path,
            {
                "op": "call",
                "name": "write_file",
                "arguments": {"rel_path": "Agents/Channels/test/SYSTEM.md", "content": "bad"},
            },
        )
        assert denied["isError"] is True
        assert not (root / "Agents/Channels/test/SYSTEM.md").exists()


def test_broker_rejects_invalid_requests_and_failures(socket_path: Path) -> None:
    def fails(*_: Any) -> str:
        raise RuntimeError("sensitive detail")

    with pytest.raises(ValueError):
        ToolBroker(socket_path, [], fails, max_steps=0)
    with ToolBroker(socket_path, [{"name": "read_file", "inputSchema": {}}], fails, max_steps=2) as broker:
        assert broker.dispatch(None)["isError"]
        assert broker.dispatch({"op": "call", "name": "read_file", "arguments": []})["isError"]
        result = request(socket_path, {"op": "call", "name": "read_file", "arguments": {}})
        assert result["isError"] and "sensitive detail" not in result["text"]


def test_broker_rejects_malformed_wire_input(socket_path: Path) -> None:
    with ToolBroker(socket_path, [], lambda *_: "", max_steps=1):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(str(socket_path))
            conn.sendall(b"not json\n")
            with conn.makefile("rb") as stream:
                assert json.loads(stream.readline())["isError"]


def test_broker_rejects_oversized_request_even_if_client_disconnects() -> None:
    import io
    from types import SimpleNamespace

    from talos.backends.mcp_broker import MAX_REQUEST, _Handler

    class Disconnected:
        def write(self, _: bytes) -> None:
            raise BrokenPipeError

    handler = object.__new__(_Handler)
    handler.connection = SimpleNamespace(settimeout=lambda _: None)
    handler.rfile = io.BytesIO(b"x" * (MAX_REQUEST + 1))
    handler.wfile = cast(Any, Disconnected())
    handler.handle()


def test_broker_waits_for_inflight_tool_before_closing(socket_path: Path) -> None:
    import threading

    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def execute(*_: Any) -> str:
        started.set()
        assert release.wait(timeout=5)
        return "done"

    broker = ToolBroker(socket_path, [{"name": "write_file", "inputSchema": {}}], execute, max_steps=1)
    broker.__enter__()
    client = threading.Thread(target=request, args=(socket_path, {"op": "call", "name": "write_file", "arguments": {}}))
    client.start()
    assert started.wait(timeout=5)

    def close() -> None:
        broker.__exit__(None, None, None)
        closed.set()

    closer = threading.Thread(target=close)
    closer.start()
    try:
        assert not closed.wait(timeout=0.1)
    finally:
        release.set()
        client.join(timeout=5)
        closer.join(timeout=5)
    assert closed.is_set()


def test_successful_note_starting_with_error_is_not_a_tool_failure(socket_path: Path, tmp_path: Path) -> None:
    from talos.agent import ConversationStore, execute_tool
    from talos.config import ChannelConfig, VaultConfig
    from talos.vault import VaultSandbox

    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.txt").write_text("Error: this is a legitimate note")
    sandbox = VaultSandbox(VaultConfig(path=root), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "db")

    def run(name: str, args: dict[str, Any]) -> tuple[str, bool]:
        status: list[bool] = []
        text = execute_tool(sandbox, store, name, args, status_out=status)
        return text, status[0]

    with ToolBroker(socket_path, [{"name": "read_file", "inputSchema": {}}], run, max_steps=1):
        result = request(socket_path, {"op": "call", "name": "read_file", "arguments": {"rel_path": "note.txt"}})
        assert result["text"] == "Error: this is a legitimate note"
        assert not result["isError"]


def test_broker_forwards_image_content_without_text_conversion(socket_path: Path) -> None:
    image = {"type": "image", "data": "c3ludGhldGlj", "mimeType": "image/jpeg"}
    with ToolBroker(socket_path, [{"name": "view_photo", "inputSchema": {}}], lambda *_: ([image], False), max_steps=1):
        reply = request(socket_path, {"op": "call", "name": "view_photo", "arguments": {}})
    assert reply["content"] == [image]
    assert not reply["isError"]
