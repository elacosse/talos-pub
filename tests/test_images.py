import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openai import APIConnectionError

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, Config, VaultConfig
from talos.service import MessageDebouncer, TelegramRouter
from talos.vault import VaultSandbox


def test_photo_and_followup_reach_model(tmp_path: Path) -> None:
    vault = VaultConfig(path=tmp_path)
    sandbox = VaultSandbox(vault, ChannelConfig(name="health", title="Health"))
    store = ConversationStore(tmp_path / "db")
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output=[], output_text="A machine")
    runner = AgentRunner(AgentConfig(), store, openai_client=client)
    router = TelegramRouter(Config(vault=vault), store, runner)
    ref = router.save_photo_attachment(b"\xff\xd8\xfftest", "What is this?")
    runner.run_turn(sandbox, ref, attachments=[ref.split("]]")[0][3:]])
    runner.run_turn(sandbox, "How do I use it?")
    messages = client.responses.create.call_args.kwargs["input"]
    assert "data:image/jpeg;base64," in str(messages)
    assert "How do I use it?" in str(messages)
    store.increment_epoch("health")
    runner.run_turn(sandbox, "New session")
    assert "data:image/jpeg;base64," not in str(client.responses.create.call_args.kwargs)


def test_photos_do_not_overwrite_and_debounce_keeps_references(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    router = TelegramRouter(Config(vault=VaultConfig(path=tmp_path)), store, MagicMock())
    first = router.save_photo_attachment(b"first")
    second = router.save_photo_attachment(b"second")
    assert first != second

    async def check() -> None:
        received = []

        async def handler(channel, parts):
            received.append(parts)

        debounce = MessageDebouncer(handler, debounce_seconds=0.001)
        await debounce.enqueue("health", "hello")
        await debounce.enqueue("health", first, attachment="first.jpg")
        await asyncio.sleep(0.02)
        assert received[0].attachments == ["first.jpg"]
        assert "hello" in received[0].text and first in received[0].text

    asyncio.run(check())


def test_missing_changed_and_untrusted_images_are_not_sent(tmp_path: Path) -> None:
    vault = VaultConfig(path=tmp_path)
    sandbox = VaultSandbox(vault, ChannelConfig(name="health", title="Health"))
    store = ConversationStore(tmp_path / "db")
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output=[], output_text="I cannot see it")
    runner = AgentRunner(AgentConfig(), store, client)
    router = TelegramRouter(Config(vault=vault), store, runner)
    ref = router.save_photo_attachment(b"\xff\xd8\xfforiginal")
    path = ref[3:-2]
    runner.run_turn(sandbox, ref, attachments=[path])
    (tmp_path / path).write_bytes(b"\xff\xd8\xffchanged")
    runner.run_turn(sandbox, "What is it?")
    sent = str(client.responses.create.call_args.kwargs["input"])
    assert "Photo unavailable" in sent
    assert "data:image/jpeg" not in sent
    runner.run_turn(sandbox, "![[outside.jpg]]")
    assert "data:image/jpeg" not in str(client.responses.create.call_args.kwargs["input"])


def test_photo_survives_tool_roundtrip(tmp_path: Path) -> None:
    vault = VaultConfig(path=tmp_path)
    sandbox = VaultSandbox(vault, ChannelConfig(name="health", title="Health"))
    store = ConversationStore(tmp_path / "db")
    client = MagicMock()
    call = SimpleNamespace(type="function_call", name="read_file", arguments='{"rel_path":"missing"}', call_id="1")
    client.responses.create.side_effect = [
        SimpleNamespace(output=[call], output_text=""),
        SimpleNamespace(output=[], output_text="Done"),
    ]
    runner = AgentRunner(AgentConfig(), store, client)
    router = TelegramRouter(Config(vault=vault), store, runner)
    ref = router.save_photo_attachment(b"\xff\xd8\xffimage")
    assert runner.run_turn(sandbox, ref, attachments=[ref[3:-2]]) == "Done"
    assert "data:image/jpeg;base64," in str(client.responses.create.call_args.kwargs["input"])


def test_unavailable_backends_and_unsafe_image_paths(tmp_path: Path) -> None:
    vault = VaultConfig(path=tmp_path)
    sandbox = VaultSandbox(vault, ChannelConfig(name="health", title="Health"))
    store = ConversationStore(tmp_path / "db")
    router = TelegramRouter(Config(vault=vault), store, MagicMock())
    ref = router.save_photo_attachment(b"\xff\xd8\xffimage")
    path = ref[3:-2]
    client = MagicMock()
    client.responses.create.side_effect = APIConnectionError(request=MagicMock())
    runner = AgentRunner(AgentConfig(), store, client)
    assert "model request failed" in runner.run_turn(sandbox, ref, attachments=[path])
    store.increment_epoch("health")
    with pytest.raises(APIConnectionError):
        runner.run_turn(sandbox, "Hello")
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8\xffimage")
    with pytest.raises(PermissionError):
        runner._read_image(sandbox, "outside.jpg")
    hidden = VaultSandbox(vault, ChannelConfig(name="health", title="Health"))
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "link.jpg").symlink_to(tmp_path / path)
    assert runner._read_image(hidden, "hidden/link.jpg") == b"\xff\xd8\xffimage"
