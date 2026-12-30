from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from telegram.error import TelegramError

from talos.agent import AgentRunner
from talos.config import Config, StorageConfig, TelegramConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.service import TelegramRouter


def _make_vault_with_channels(tmp_path: Path, channels: dict[str, str]) -> VaultConfig:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    for name, yaml_text in channels.items():
        ch_dir = vault / ".agents" / "channels" / name
        ch_dir.mkdir(parents=True, exist_ok=True)
        (ch_dir / "channel.yaml").write_text(yaml_text, encoding="utf-8")
    return VaultConfig(
        path=vault,
        channels_dir=".agents/channels",
        skills_dir=".agents/skills",
        attachments_dir="DataLake/imgs",
    )


def test_last_assistant_channel_lookup(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")

    # Empty eligible set and empty DB return None
    assert store.last_assistant_channel([]) is None
    assert store.last_assistant_channel(["gtd", "health"]) is None

    # User-only messages do not count as assistant messages
    store.add_message("gtd", "user", "hi")
    assert store.last_assistant_channel(["gtd", "health"]) is None

    # Assistant turn and subsequent heartbeat advance the latest channel
    store.add_message("gtd", "assistant", "Done!")
    assert store.last_assistant_channel(["gtd", "health"]) == "gtd"

    store.add_message("health", "assistant", "Time to stretch")
    assert store.last_assistant_channel(["gtd", "health"]) == "health"

    # Excluded (removed or dedicated-bot) channels are skipped
    store.add_message("removed-ch", "assistant", "Old message")
    store.add_message("dedicated-bot-ch", "assistant", "DM reply")
    assert store.last_assistant_channel(["gtd", "health"]) == "health"


def test_general_channel_routes_to_last_active_channel(tmp_path: Path) -> None:
    vcfg = _make_vault_with_channels(
        tmp_path,
        {
            "gtd": "title: GTD\ntopic_id: 25\n",
            "health": "title: Health\ntopic_id: 2\n",
            "private": "title: Private\ntopic_id: 99\nbot_token_env: PRIVATE_BOT\n",
        },
    )
    cfg = Config(
        storage=StorageConfig(db_path=str(tmp_path / "talos.db")),
        vault=vcfg,
        telegram=TelegramConfig(allowed_user_id=777, chat_id=-100),
    )
    store = ConversationStore(cfg.storage.db_path)
    mock_openai = MagicMock()
    mock_openai.responses.create.return_value = SimpleNamespace(
        status="completed", output=[], output_text="Plain reply"
    )
    runner = AgentRunner(cfg.agent, store, openai_client=mock_openai)
    router = TelegramRouter(cfg, store, runner, debounce_seconds=0.01)

    tg_app = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    handlers = tg_app.handlers[0]
    cmd_new_cb = handlers[1].callback
    msg_cb = handlers[2].callback
    cmd_dream_cb = handlers[3].callback

    async def exercise() -> None:
        replies_sent: list[str] = []
        bot_sent: list[tuple[int, int | None, str]] = []
        bot_forwarded: list[tuple[int, int, int, int]] = []
        fail_forward = False
        sent_event = asyncio.Event()

        async def reply_text(text: str) -> None:
            replies_sent.append(text)

        async def send_message(chat_id: int, message_thread_id: int | None, text: str) -> None:
            bot_sent.append((chat_id, message_thread_id, text))
            sent_event.set()

        async def forward_message(chat_id: int, from_chat_id: int, message_id: int, message_thread_id: int) -> None:
            if fail_forward:
                raise TelegramError("forward failed")
            bot_forwarded.append((chat_id, from_chat_id, message_id, message_thread_id))

        fake_ctx = SimpleNamespace(bot=SimpleNamespace(send_message=send_message, forward_message=forward_message))

        def make_update(text: str, thread_id: int | None, message_id: int = 101) -> SimpleNamespace:
            return SimpleNamespace(
                effective_message=SimpleNamespace(
                    chat_id=-100,
                    message_id=message_id,
                    message_thread_id=thread_id,
                    reply_text=reply_text,
                    voice=None,
                    photo=None,
                    document=None,
                    text=text,
                ),
                effective_user=SimpleNamespace(id=777),
            )

        # 1. Cold start: General message ignored silently when no assistant history exists
        await msg_cb(make_update("hello?", None), fake_ctx)
        await asyncio.sleep(0.03)
        assert bot_sent == []
        assert replies_sent == []

        # 2. Dedicated-bot assistant messages do not qualify for main-bot General routing
        store.add_message("private", "assistant", "Private bot reply")
        await msg_cb(make_update("still cold", None), fake_ctx)
        await asyncio.sleep(0.03)
        assert bot_sent == []

        # 3. Last main-bot assistant message routes General message to that channel's topic (plain text + forward)
        store.add_message("gtd", "assistant", "Task captured")
        store.add_message("private", "assistant", "Newer dedicated bot message")
        sent_event.clear()
        await msg_cb(make_update("add milk too", None, message_id=501), fake_ctx)
        await asyncio.wait_for(sent_event.wait(), timeout=2.0)
        assert bot_forwarded == [(-100, -100, 501, 25)]
        assert bot_sent == [(-100, 25, "Plain reply")]
        assert store.get_recent_messages("gtd", limit=5)[-2]["content"] == "add milk too"

        # 4. Restart recovery: fresh TelegramRouter uses DB history with no in-memory state
        restarted_router = TelegramRouter(cfg, store, runner, debounce_seconds=0.01)
        recovered = restarted_router.resolve_general_channel()
        assert recovered is not None
        assert recovered.name == "gtd"

        # 5. Direct specialist topic still routes directly without forwarding and updates last active channel
        bot_sent.clear()
        bot_forwarded.clear()
        sent_event.clear()
        await msg_cb(make_update("ran 5k", 2, message_id=502), fake_ctx)
        await asyncio.wait_for(sent_event.wait(), timeout=2.0)
        assert bot_forwarded == []
        assert bot_sent == [(-100, 2, "Plain reply")]

        # Follow-up in General now routes to health (topic 2); forward error does not block the reply
        bot_sent.clear()
        sent_event.clear()
        fail_forward = True
        await msg_cb(make_update("felt great", None, message_id=503), fake_ctx)
        await asyncio.wait_for(sent_event.wait(), timeout=2.0)
        assert bot_forwarded == []
        assert bot_sent == [(-100, 2, "Plain reply")]
        fail_forward = False

        # 6. Slash commands (/new, /dream) in General are not routed
        assert store.get_epoch("health") == 0
        await cmd_new_cb(make_update("/new", None), fake_ctx)
        assert store.get_epoch("health") == 0
        assert replies_sent == []

        await cmd_dream_cb(make_update("/dream", None), fake_ctx)
        assert replies_sent == ["Memory dreaming is disabled."]

    asyncio.run(exercise())


def test_general_channel_target_without_topic_id_replies_in_general(tmp_path: Path) -> None:
    vcfg = _make_vault_with_channels(
        tmp_path,
        {
            "gtd": "title: GTD\ntopic_id: 25\n",
            "inbox": "title: Inbox\n",
        },
    )
    cfg = Config(
        storage=StorageConfig(db_path=str(tmp_path / "talos.db")),
        vault=vcfg,
        telegram=TelegramConfig(allowed_user_id=777, chat_id=-100),
    )
    store = ConversationStore(cfg.storage.db_path)
    store.add_message("inbox", "assistant", "Ready")

    mock_openai = MagicMock()
    mock_openai.responses.create.return_value = SimpleNamespace(
        status="completed", output=[], output_text="Inbox reply"
    )
    runner = AgentRunner(cfg.agent, store, openai_client=mock_openai)
    router = TelegramRouter(cfg, store, runner, debounce_seconds=0.01)
    tg_app = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    msg_cb = tg_app.handlers[0][2].callback

    async def exercise() -> None:
        bot_sent: list[tuple[int, int | None, str]] = []
        sent_event = asyncio.Event()

        async def send_message(chat_id: int, message_thread_id: int | None, text: str) -> None:
            bot_sent.append((chat_id, message_thread_id, text))
            sent_event.set()

        fake_ctx = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        upd = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100,
                message_thread_id=None,
                reply_text=MagicMock(),
                voice=None,
                photo=None,
                document=None,
                text="note this",
            ),
            effective_user=SimpleNamespace(id=777),
        )
        await msg_cb(upd, fake_ctx)
        await asyncio.wait_for(sent_event.wait(), timeout=2.0)
        assert bot_sent == [(-100, None, "Inbox reply")]

    asyncio.run(exercise())
