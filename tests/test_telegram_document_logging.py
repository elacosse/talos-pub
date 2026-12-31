import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from talos.agent import ConversationStore
from talos.config import Config, TelegramConfig, VaultConfig
from talos.service import TelegramRouter


def test_document_routing_logs_missing_sender_without_document_contents(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = Config(vault=VaultConfig(path=tmp_path), telegram=TelegramConfig(allowed_user_id=123))
    router = TelegramRouter(cfg, ConversationStore(tmp_path / "db"), MagicMock())
    handler = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11").handlers[0][2]
    message = SimpleNamespace(document=SimpleNamespace(file_name="private.pdf"), message_thread_id=28)
    with caplog.at_level(logging.WARNING, logger="talos.service"):
        asyncio.run(handler.callback(SimpleNamespace(effective_message=message, effective_user=None), MagicMock()))
    assert "authorized=False" in caplog.text
    assert "private.pdf" not in caplog.text
    with caplog.at_level(logging.WARNING, logger="talos.service"):
        asyncio.run(
            handler.callback(
                SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=123)), MagicMock()
            )
        )
    assert "channel not found" in caplog.text
