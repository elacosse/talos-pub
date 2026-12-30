import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telegram import Update

from talos.agent import ConversationStore
from talos.config import ChannelConfig, Config, TelegramConfig, VaultConfig
from talos.service import TelegramRouter


def test_telegram_pdf_is_saved_and_sent_to_paper_agent(tmp_path: Path) -> None:
    cfg = Config(vault=VaultConfig(path=tmp_path), telegram=TelegramConfig(allowed_user_id=123))
    runner = MagicMock()
    runner.run_turn.return_value = "reviewed"
    router = TelegramRouter(cfg, ConversationStore(tmp_path / "db"), runner, debounce_seconds=0.001)
    channel = ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    router.resolve_channel = MagicMock(return_value=channel)
    app = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    handler = app.handlers[0][2]
    update = Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 2, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "A"},
                "document": {
                    "file_id": "x",
                    "file_unique_id": "y",
                    "file_name": "paper.pdf",
                    "mime_type": "application/pdf",
                },
                "caption": "Review this paper",
            },
        },
        app.bot,
    )
    assert handler.check_update(update)

    async def run() -> None:
        sent = asyncio.Event()

        async def send_message(**kwargs: object) -> None:
            sent.set()

        file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"%PDF-1.4\npaper")))
        document = SimpleNamespace(
            get_file=AsyncMock(return_value=file), file_size=14, mime_type="application/pdf", file_name="paper.pdf"
        )
        message = SimpleNamespace(
            chat_id=2,
            message_thread_id=None,
            voice=None,
            photo=None,
            document=document,
            caption="Review this paper",
            text=None,
            reply_text=AsyncMock(),
        )
        await handler.callback(
            SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=123)),
            SimpleNamespace(bot=SimpleNamespace(send_message=send_message)),
        )
        await asyncio.wait_for(sent.wait(), 2)

    asyncio.run(run())
    args = runner.run_turn.call_args
    text = args.args[1]
    assert "Review this paper" in text
    path = text.split("PDF attachment: ", 1)[1].splitlines()[0]
    assert (tmp_path / path).read_bytes() == b"%PDF-1.4\npaper"
    assert "attachments" not in args.kwargs


def test_pdf_upload_reports_invalid_or_disallowed_files(tmp_path: Path) -> None:
    cfg = Config(vault=VaultConfig(path=tmp_path), telegram=TelegramConfig(allowed_user_id=123))
    runner = MagicMock()
    router = TelegramRouter(cfg, ConversationStore(tmp_path / "db"), runner)
    channel = ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    router.resolve_channel = MagicMock(return_value=channel)
    handler = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11").handlers[0][2]

    async def run() -> None:
        document = SimpleNamespace(
            file_size=5,
            mime_type="application/pdf",
            file_name="paper.pdf",
            get_file=AsyncMock(return_value=SimpleNamespace(download_as_bytearray=AsyncMock(return_value=b"wrong"))),
        )
        message = SimpleNamespace(
            chat_id=2,
            message_thread_id=None,
            voice=None,
            photo=None,
            document=document,
            caption=None,
            text=None,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=123))
        context = SimpleNamespace(bot=MagicMock())
        await handler.callback(update, context)
        assert "Could not receive" in message.reply_text.call_args.args[0]
        from unittest.mock import patch

        document.file_size = None
        with patch("talos.service.MAX_MODEL_PDF_BYTES", 4):
            await handler.callback(update, context)
        assert "Could not receive" in message.reply_text.call_args.args[0]
        document.file_size = 50 * 1024 * 1024
        await handler.callback(update, context)
        assert "exceeds" in message.reply_text.call_args.args[0]
        document.file_size = 5
        channel.zotero_group_id = None
        await handler.callback(update, context)
        assert "not enabled" in message.reply_text.call_args.args[0]
        document.mime_type = "text/plain"
        document.file_name = "notes.txt"
        await handler.callback(update, context)
        assert "PDF document" in message.reply_text.call_args.args[0]
        runner.run_turn.assert_not_called()

    asyncio.run(run())
