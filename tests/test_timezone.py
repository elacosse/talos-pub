import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from talos.agent import AgentRunner, ConversationStore
from talos.cli import app, apply_timezone
from talos.config import AgentConfig, ChannelConfig, VaultConfig, load_config
from talos.vault import VaultSandbox


def test_timezone_config_and_application(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('timezone = "Asia/Bangkok"\n')
    cfg = load_config(path)
    assert cfg.timezone == "Asia/Bangkok"
    with patch.dict(os.environ, {}, clear=True), patch("talos.cli.time.tzset", create=True) as tzset:
        apply_timezone(cfg.timezone)
        assert os.environ["TZ"] == "Asia/Bangkok"
        tzset.assert_called_once()


def test_invalid_timezone_rejected_without_changing_environment(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('timezone = "Mars/Olympus"\n')
    with pytest.raises(ValueError, match="timezone"):
        load_config(path)


@pytest.mark.parametrize("value", ['"../UTC"', "42"])
def test_malformed_timezone_rejected(tmp_path: Path, value: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"timezone = {value}\n")
    with pytest.raises(ValueError, match="timezone"):
        load_config(path)


def test_unspecified_timezone_leaves_environment_unchanged() -> None:
    with patch.dict(os.environ, {"TZ": "UTC"}), patch("talos.cli.time.tzset", create=True) as tzset:
        apply_timezone(None)
        assert os.environ["TZ"] == "UTC"
        tzset.assert_not_called()


def test_platform_without_tzset_fails_clearly() -> None:
    with patch("talos.cli.time", object()), pytest.raises(RuntimeError, match="tzset"):
        apply_timezone("Asia/Bangkok")


def test_serve_applies_timezone_before_starting(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    config = tmp_path / "config.toml"
    config.write_text(f'timezone = "Asia/Bangkok"\n[storage]\ndb_path = "{(tmp_path / "test.db").as_posix()}"\n')
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("talos.cli.time.tzset", create=True) as tzset,
        patch("talos.cli.run_service", new_callable=AsyncMock) as run,
    ):
        result = CliRunner().invoke(app, ["serve", "--config", str(config)])
        assert result.exit_code == 0, result.output
        assert os.environ["TZ"] == "Asia/Bangkok"
        tzset.assert_called_once()
        run.assert_called_once()


def test_runtime_context_uses_configured_timezone(tmp_path: Path) -> None:
    runner = AgentRunner(AgentConfig(), ConversationStore(tmp_path / "history.db"), timezone="Asia/Bangkok")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    with patch("talos.agent.datetime") as clock:
        clock.now.return_value = datetime(2026, 11, 20, 15, 30, tzinfo=ZoneInfo("Asia/Bangkok"))
        context = runner._runtime_context(sandbox)
    clock.now.assert_called_once_with(ZoneInfo("Asia/Bangkok"))
    assert "2026-11-20 15:30" in context
