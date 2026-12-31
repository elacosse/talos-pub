from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from talos.agent import AgentRunner
from talos.config import AgentConfig, ChannelConfig, VaultConfig, load_channels
from talos.conversation_store import ConversationStore
from talos.vault import VaultSandbox


def _seed_messages(store: ConversationStore, channel: str, count: int) -> list[str]:
    markers: list[str] = []
    for idx in range(1, count + 1):
        role = "user" if idx % 2 == 1 else "assistant"
        text = f"hist-msg-{idx:02d}"
        store.add_message(channel, role, text)
        markers.append(text)
    return markers


def test_history_messages_defaults_to_20(tmp_path: Path) -> None:
    channel_dir = tmp_path / "Agents/Channels/general"
    channel_dir.mkdir(parents=True)
    (channel_dir / "channel.yaml").write_text("title: General\n", encoding="utf-8")
    channels = load_channels(VaultConfig(path=tmp_path))
    assert channels["general"].history_messages == 20


@pytest.mark.parametrize("value", [0, 1, 20, 200])
def test_history_messages_accepts_valid_boundaries(tmp_path: Path, value: int) -> None:
    channel_dir = tmp_path / "Agents/Channels/general"
    channel_dir.mkdir(parents=True)
    (channel_dir / "channel.yaml").write_text(f"title: General\nhistory_messages: {value}\n", encoding="utf-8")
    assert load_channels(VaultConfig(path=tmp_path))["general"].history_messages == value


@pytest.mark.parametrize("raw_value", ["-1", "201", "true", "false", '"10"', "5.5", "null"])
def test_history_messages_rejects_invalid_values(tmp_path: Path, raw_value: str) -> None:
    channel_dir = tmp_path / "Agents/Channels/general"
    channel_dir.mkdir(parents=True)
    (channel_dir / "channel.yaml").write_text(f"title: General\nhistory_messages: {raw_value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="history_messages"):
        load_channels(VaultConfig(path=tmp_path))


def test_store_zero_limit_returns_empty_while_preserving_search(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    msg_id = store.add_message("general", "user", "remember marathon training goal")
    store.add_attachments(msg_id, [("DataLake/imgs/a.jpg", "abc")])
    store.add_message("general", "assistant", "Noted your marathon training goal.")

    assert store.get_recent_messages("general", limit=0) == []
    assert store.recent_messages_with_attachments("general", limit=0) == ([], [])
    assert store.get_recent_messages("general", limit=-5) == []
    assert store.recent_messages_with_attachments("general", limit=-5) == ([], [])

    matches = store.search_history("general", "marathon")
    assert len(matches) == 2


@pytest.mark.parametrize("limit", [0, 4, 12])
def test_openai_backend_honors_channel_history_messages(tmp_path: Path, limit: int) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    markers = _seed_messages(store, "general", 15)
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="general", title="General", history_messages=limit),
    )
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[], output_text="ack")
    runner = AgentRunner(AgentConfig(backend="openai"), store, openai_client=client)
    assert runner.run_turn(sandbox, "current-turn-token") == "ack"

    sent = client.responses.create.call_args.kwargs["input"]
    history_sent = [item["content"] for item in sent[2:-1]]

    expected = markers[-limit:] if limit > 0 else []
    assert history_sent == expected
    assert store.search_history("general", "current-turn-token")


def test_openai_zero_history_with_current_photo_attachment(tmp_path: Path) -> None:
    img_dir = tmp_path / "DataLake/imgs"
    img_dir.mkdir(parents=True)
    (img_dir / "photo.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    store = ConversationStore(tmp_path / "talos.db")
    _seed_messages(store, "general", 5)
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="general", title="General", history_messages=0),
    )
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[], output_text="saw photo")
    runner = AgentRunner(AgentConfig(backend="openai"), store, openai_client=client)
    assert runner.run_turn(sandbox, "check this", attachments=["DataLake/imgs/photo.jpg"]) == "saw photo"
    sent = client.responses.create.call_args.kwargs["input"]
    assert len(sent) == 3  # system + runtime_context + current user message with image
    assert isinstance(sent[-1]["content"], list)
    assert any(part.get("type") == "input_image" for part in sent[-1]["content"])


@pytest.mark.parametrize("limit", [0, 4, 12])
def test_pi_backend_honors_channel_history_messages(tmp_path: Path, limit: int) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    markers = _seed_messages(store, "general", 15)
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="general", title="General", history_messages=limit),
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="local-model"),
        store,
    )
    events = [
        {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "pi-ok"}]},
        },
        {"type": "agent_end"},
    ]
    with patch(
        "talos.backends.pi_local.run_pi",
        return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), ""),
    ) as run:
        assert runner.run_turn(sandbox, "pi-turn-token") == "pi-ok"

    prompt = run.call_args.args[1]
    expected = set(markers[-limit:] if limit > 0 else [])
    for marker in markers:
        assert (marker in prompt) == (marker in expected)
    assert store.search_history("general", "pi-turn-token")


@pytest.mark.parametrize("limit", [0, 4, 12])
def test_heartbeat_honors_channel_history_messages(tmp_path: Path, limit: int) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    markers = _seed_messages(store, "general", 15)
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="general", title="General", history_messages=limit),
    )
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(
        status="completed", output=[], output_text="heartbeat-update"
    )
    runner = AgentRunner(AgentConfig(backend="openai"), store, openai_client=client)
    assert runner.run_heartbeat(sandbox, "Check in") == "heartbeat-update"
    sent = client.responses.create.call_args.kwargs["input"]
    history_sent = [item["content"] for item in sent[2:-1]]
    assert history_sent == (markers[-limit:] if limit > 0 else [])
