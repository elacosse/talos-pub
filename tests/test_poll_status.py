import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from talos.agent import ConversationStore
from talos.cli import app
from talos.config import Config
from talos.granola import GranolaClient, granola_poll_loop
from talos.papers.zotero_sync import ZoteroBackoff
from talos.poll_status import read_granola_conflicts, read_poll_status, status_for
from talos.service import ZoteroPartialSync, sync_zotero_groups, zotero_poll_loop


def test_status_records_survive_restart_and_preserve_success(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    store = ConversationStore(path)
    store.poll_started("granola")
    store.poll_succeeded("granola", 12)
    before = read_poll_status(path)["granola"]
    assert before["last_success"] and before["last_count"] == 12
    store.poll_started("granola")
    store.poll_failed("granola", "TimeoutError")
    after = read_poll_status(path)["granola"]
    assert after["last_success"] == before["last_success"]
    assert after["last_count"] == 12 and after["error_category"] == "TimeoutError"
    assert status_for(after, enabled=True, credentials=True) == "failed"


def test_status_missing_and_disabled_do_not_create_database(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite"
    assert read_poll_status(path) == {}
    assert not path.exists()
    assert status_for(None, enabled=False, credentials=False) == "disabled"
    assert status_for(None, enabled=True, credentials=False) == "missing credentials"
    assert status_for(None, enabled=True, credentials=True) == "never run"


def test_status_handles_database_created_before_health_table(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    sqlite3.connect(path).close()
    assert read_poll_status(path) == {}
    assert read_granola_conflicts(path) == []


def test_poll_loops_record_success_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ConversationStore(tmp_path / "db")
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    with (
        patch("talos.granola.sync_recent_granola_notes", return_value=["one", "two"]),
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(Config(), store, GranolaClient(api_key="secret")))
    with (
        patch("talos.service.sync_zotero_groups", side_effect=RuntimeError("private contents")),
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(zotero_poll_loop(Config(), store))
    statuses = read_poll_status(tmp_path / "db")
    assert statuses["granola"]["state"] == "healthy" and statuses["granola"]["last_count"] == 2
    assert statuses["zotero"]["state"] == "failed" and statuses["zotero"]["error_category"] == "RuntimeError"
    assert "private contents" not in str(statuses)


@pytest.mark.parametrize("outcome,state", [(3, "healthy"), (ZoteroBackoff(600), "failed")])
def test_zotero_health_records_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome, state: str) -> None:
    store = ConversationStore(tmp_path / "db")
    monkeypatch.setenv("ZOTERO_API_KEY", "secret")
    mock_settings = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    with (
        patch("talos.service.sync_zotero_groups", **mock_settings),
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(zotero_poll_loop(Config(), store))
    assert read_poll_status(tmp_path / "db")["zotero"]["state"] == state


def test_status_cli_reports_missing_and_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndb_path = "{tmp_path / "missing.db"}"\n[granola]\npoll_interval_minutes=0\n')
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    result = CliRunner().invoke(app, ["status", "--config", str(config)])
    assert result.exit_code == 0
    assert "disabled" in result.output and "missing credentials" in result.output
    assert not (tmp_path / "missing.db").exists()


def test_status_cli_shows_persisted_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "db"
    store = ConversationStore(path)
    store.poll_started("granola")
    store.poll_succeeded("granola", 2)
    store.save_granola_conflict("evt", "note", "Granola/needs-review.md", "digest")
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndb_path = "{path}"\n')
    monkeypatch.setenv("GRANOLA_API_KEY", "key")
    result = CliRunner().invoke(app, ["status", "--config", str(config)])
    assert result.exit_code == 0 and "granola: healthy" in result.output and "last_count: 2" in result.output
    assert "needs review: Granola/needs-review.md" in result.output


def test_zotero_snapshot_saved_after_reconciliation_and_partial_reported(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    item = {"key": "PARENT01", "data": {"itemType": "journalArticle"}}
    channel = type("Channel", (), {"zotero_group_id": "123"})()
    with (
        patch("talos.service.load_channels", return_value={"papers": channel}),
        patch("talos.service.fetch_incremental_items", return_value=({"PARENT01": item}, 1, True)),
        patch("talos.service.sync_library", return_value=1),
        pytest.raises(ZoteroPartialSync),
    ):
        sync_zotero_groups(Config(), "key", store)
    assert store.zotero_snapshot("123")[0] == 1


def test_zotero_snapshot_not_advanced_if_reconciliation_fails(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    channel = type("Channel", (), {"zotero_group_id": "123"})()
    with (
        patch("talos.service.load_channels", return_value={"papers": channel}),
        patch("talos.service.fetch_incremental_items", return_value=({}, 1, True)),
        patch("talos.service.sync_library", side_effect=RuntimeError("disk failure")),
        pytest.raises(RuntimeError),
    ):
        sync_zotero_groups(Config(), "key", store)
    assert store.zotero_snapshot("123")[0] is None


def test_unchanged_zotero_snapshot_still_reconciles(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    store.save_zotero_snapshot("123", 1, {})
    channel = type("Channel", (), {"zotero_group_id": "123"})()
    with (
        patch("talos.service.load_channels", return_value={"papers": channel}),
        patch("talos.service.fetch_incremental_items", return_value=({}, 1, False)),
        patch("talos.service.sync_library", return_value=0) as sync,
    ):
        assert sync_zotero_groups(Config(), "key", store) == 0
    assert sync.call_count == 1 and store.zotero_snapshot("123")[0] == 1
