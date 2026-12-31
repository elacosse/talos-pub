import asyncio
from unittest.mock import patch

import httpx
import pytest

from talos.agent import ConversationStore
from talos.config import Config
from talos.granola import GranolaBackoff, GranolaClient, granola_poll_loop, granola_retry_delay


def test_persistent_rate_limit_has_bounded_attempts() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "0"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = GranolaClient(api_key="key", http_client=http)
        with patch("talos.granola.time.sleep"), pytest.raises(GranolaBackoff):
            client.list_notes()
    assert len(calls) == 3


@pytest.mark.parametrize("header", ["invalid", "120"])
def test_long_or_invalid_retry_is_deferred(header: str) -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(503, headers={"Retry-After": header}))
    ) as http:
        with pytest.raises(GranolaBackoff) as exc:
            GranolaClient(api_key="key", http_client=http).list_notes()
    assert exc.value.seconds >= (120 if header == "120" else 60)


def test_scheduler_respects_deferred_retry(tmp_path) -> None:
    store = ConversationStore(tmp_path / "db")
    config = Config()
    config.granola.poll_interval_minutes = 1
    with (
        patch("talos.granola.sync_recent_granola_notes", side_effect=GranolaBackoff(600)),
        patch("talos.granola.asyncio.sleep", side_effect=asyncio.CancelledError) as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(config, store, GranolaClient(api_key="key")))
    sleep.assert_awaited_once_with(600)


def test_retry_after_date_and_missing_value() -> None:
    assert granola_retry_delay(None) == 60
    assert granola_retry_delay("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert granola_retry_delay("Wed, 21 Oct 2015 07:28:00") == 60
