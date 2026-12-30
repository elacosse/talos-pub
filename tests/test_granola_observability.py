import asyncio
import logging
from unittest.mock import patch

import pytest

from talos.agent import ConversationStore
from talos.config import Config
from talos.granola import GranolaClient, granola_poll_loop


def test_granola_poll_logs_failure_without_sensitive_message(tmp_path, caplog) -> None:
    store = ConversationStore(tmp_path / "db")
    client = GranolaClient(api_key="test-key")
    with (
        caplog.at_level(logging.WARNING, logger="talos.service"),
        patch("talos.granola.sync_recent_granola_notes", side_effect=RuntimeError("private note contents")),
        patch("talos.granola.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(Config(), store, client))
    assert "Granola" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "private note contents" not in caplog.text
