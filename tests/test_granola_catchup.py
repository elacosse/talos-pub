from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from talos.agent import ConversationStore
from talos.config import Config
from talos.granola import GranolaClient, sync_recent_granola_notes


def test_catchup_processes_more_than_ten_and_is_idempotent(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    client = MagicMock()
    client.list_notes.return_value = [{"id": f"note-{i}", "updated_at": "same-time"} for i in range(15)]
    with patch("talos.granola.process_granola_event", side_effect=lambda nid, *_, **__: nid):
        assert len(sync_recent_granola_notes(Config(), store, client)) == 15
        assert sync_recent_granola_notes(Config(), ConversationStore(tmp_path / "db"), client) == []
    client.list_notes.assert_called_with(limit=None, folder_id=None)


def test_catchup_retries_failure_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "db"
    store = ConversationStore(path)
    client = MagicMock()
    client.list_notes.return_value = [{"id": "first", "updated_at": "1"}, {"id": "second", "updated_at": "1"}]
    with patch("talos.granola.process_granola_event", side_effect=["first", RuntimeError("failure")]):
        with pytest.raises(RuntimeError):
            sync_recent_granola_notes(Config(), store, client)
    with patch("talos.granola.process_granola_event", return_value="second") as process:
        assert sync_recent_granola_notes(Config(), ConversationStore(path), client) == ["second"]
    assert process.call_count == 1


def test_catchup_does_not_mark_in_progress_work_complete(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "db")
    client = MagicMock()
    client.list_notes.return_value = [{"id": "note", "updated_at": "1"}]

    def process(*_args: object, **_kwargs: object) -> str:
        assert not store.event_is_claimed("poll:note:1")
        return "note"

    with patch("talos.granola.process_granola_event", side_effect=process):
        assert sync_recent_granola_notes(Config(), store, client) == ["note"]
    assert store.event_is_claimed("poll:note:1")


def test_catchup_preserves_edited_legacy_note_and_processes_other_notes(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, render_granola_markdown

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    client = MagicMock()
    edited = {"id": "legacy", "title": "Legacy", "created_at": "2026-10-01"}
    new = {"id": "new", "title": "New", "created_at": "2026-10-01"}
    client.list_notes.return_value = [{"id": "legacy", "updated_at": "1"}, {"id": "new", "updated_at": "1"}]
    client.fetch_note_with_transcript.side_effect = [edited, new]
    filename, markdown = render_granola_markdown(edited)
    folder = tmp_path / "Granola"
    folder.mkdir()
    original = markdown + "\nMy own notes.\n"
    (folder / filename).write_text(original)
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, store, client)
    assert (folder / filename).read_text() == original
    assert not store.event_is_claimed("poll:legacy:1")
    assert store.event_is_claimed("poll:new:1")
    assert len(store.granola_conflicts()) == 1
    client.fetch_note_with_transcript.reset_mock()
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, store, client)
    client.fetch_note_with_transcript.assert_not_called()
    assert (folder / filename).read_text() == original
    (folder / filename).unlink()
    client.fetch_note_with_transcript.side_effect = None
    client.fetch_note_with_transcript.return_value = edited
    assert len(sync_recent_granola_notes(config, store, client)) == 1
    assert store.granola_conflicts() == []


def test_catchup_updates_unedited_note_and_preserves_later_edits(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    client = MagicMock()
    note = {"id": "new", "title": "New", "created_at": "2026-10-01", "summary": "first"}
    client.list_notes.return_value = [{"id": "new", "updated_at": "1"}]
    client.fetch_note_with_transcript.return_value = note
    path = tmp_path / sync_recent_granola_notes(config, store, client)[0]
    note["summary"] = "updated"
    client.list_notes.return_value = [{"id": "new", "updated_at": "2"}]
    sync_recent_granola_notes(config, store, client)
    assert "updated" in path.read_text()
    path.write_text(path.read_text() + "\nmy edit")
    note["summary"] = "later"
    client.list_notes.return_value = [{"id": "new", "updated_at": "3"}]
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, store, client)
    assert "my edit" in path.read_text() and "later" not in path.read_text()


def test_catchup_does_not_duplicate_renamed_meeting_note(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, render_granola_markdown

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    folder = tmp_path / "Granola"
    folder.mkdir()
    note = {"id": "legacy", "title": "New title", "created_at": "2026-10-01"}
    _, markdown = render_granola_markdown(note)
    (folder / "my-renamed-note.md").write_text(
        markdown.replace('granola_id: "legacy"', "granola_id: legacy") + "\nMy edit."
    )
    client = MagicMock()
    client.list_notes.return_value = [{"id": "legacy", "updated_at": "1"}]
    client.fetch_note_with_transcript.return_value = note
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, store, client)
    assert len(list(folder.glob("*.md"))) == 1
    assert "My edit." in (folder / "my-renamed-note.md").read_text()


def test_existing_note_index_skips_invalid_and_detects_duplicate_ids(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, index_granola_notes

    folder = tmp_path / "Granola"
    folder.mkdir()
    (folder / "plain.md").write_text("No metadata")
    (folder / "bad.md").write_text("---\nbroken: [\n---\n")
    (folder / "scalar.md").write_text("---\ntext\n---\n")
    (folder / "empty.md").write_text("---\ntitle: foo\n---\n")
    for name in ("one.md", "two.md"):
        (folder / name).write_text("---\ngranola_id: duplicate\n---\n")
    (folder / "link.md").symlink_to(folder / "one.md")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    index, duplicates = index_granola_notes(config)
    assert "duplicate" in index and duplicates == {"duplicate"}
    client = MagicMock()
    client.list_notes.return_value = [{"id": "duplicate", "updated_at": "1"}]
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, ConversationStore(tmp_path / "db"), client)
    client.fetch_note_with_transcript.assert_not_called()


def test_catchup_preserves_tracked_note_if_identity_changes(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, process_granola_event

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    client = MagicMock()
    client.fetch_note_with_transcript.return_value = {"id": "first", "title": "Meeting"}
    path = tmp_path / process_granola_event("first", config, client, store=store)
    path.write_text('---\ngranola_id: "another"\n---\nUser content')
    with pytest.raises(GranolaConflict):
        process_granola_event("first", config, client, store=store)
    assert "User content" in path.read_text()
    assert len(list(path.parent.glob("*.md"))) == 1


@pytest.mark.parametrize("cursor", [None, "same"])
def test_incomplete_or_repeated_pagination_fails_visible(cursor: str | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"notes": [], "hasMore": True, "cursor": cursor})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http, pytest.raises(RuntimeError, match="cursor"):
        GranolaClient(api_key="key", http_client=http).list_notes()


def test_catchup_preserves_existing_folder_when_api_has_no_membership(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import render_granola_markdown

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    note = {"id": "legacy", "title": "Meeting", "created_at": "2026-08-04", "folder_membership": []}
    client = MagicMock()
    client.list_notes.return_value = [{"id": "legacy", "updated_at": "1"}]
    client.fetch_note_with_transcript.return_value = note
    filename, local = render_granola_markdown({**note, "folder_membership": [{"name": "relationships"}]})
    (tmp_path / "Granola").mkdir()
    path = tmp_path / "Granola" / filename
    path.write_text(local)
    assert sync_recent_granola_notes(config, store, client) == [f"Granola/{filename}"]
    assert path.read_text() == local
    assert store.granola_conflicts() == []


def test_missing_folder_preserves_label_without_overwriting_user_edits(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, render_granola_markdown

    store = ConversationStore(tmp_path / "db")
    config = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    note = {"id": "legacy", "title": "Meeting", "created_at": "2026-08-04", "folder_membership": []}
    client = MagicMock()
    client.list_notes.return_value = [{"id": "legacy", "updated_at": "1"}]
    client.fetch_note_with_transcript.return_value = note
    filename, local = render_granola_markdown({**note, "folder_membership": [{"name": "relationships"}]})
    (tmp_path / "Granola").mkdir()
    path = tmp_path / "Granola" / filename
    path.write_text(local + "\nPersonal edit.\n")
    with pytest.raises(GranolaConflict):
        sync_recent_granola_notes(config, store, client)
    assert path.read_text().endswith("Personal edit.\n")


@pytest.mark.parametrize("old_folder", [None, 'granola_folder: "two\n lines"'])
def test_missing_or_multiline_folder_does_not_disable_conflict_protection(
    tmp_path: Path, old_folder: str | None
) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import GranolaConflict, process_granola_event, render_granola_markdown

    note = {"id": "legacy", "title": "Meeting", "created_at": "2026-08-04"}
    filename, rendered = render_granola_markdown(note)
    old = rendered.replace('granola_folder: ""', old_folder or 'other_metadata: "x"')
    folder = tmp_path / "Granola"
    folder.mkdir()
    (folder / filename).write_text(old)
    client = MagicMock()
    client.fetch_note_with_transcript.return_value = note
    cfg = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    with pytest.raises(GranolaConflict):
        process_granola_event("legacy", cfg, client, store=ConversationStore(tmp_path / "db"))
    assert (folder / filename).read_text() == old


def test_supplied_folder_takes_precedence(tmp_path: Path) -> None:
    from talos.config import GranolaConfig, VaultConfig
    from talos.granola import process_granola_event, render_granola_markdown

    note = {"id": "legacy", "title": "Meeting", "created_at": "2026-08-04", "folder_membership": [{"name": "work"}]}
    filename, rendered = render_granola_markdown(note)
    folder = tmp_path / "Granola"
    folder.mkdir()
    (folder / filename).write_text(rendered)
    client = MagicMock()
    client.fetch_note_with_transcript.return_value = note
    cfg = Config(vault=VaultConfig(path=tmp_path), granola=GranolaConfig(save_folder="Granola"))
    process_granola_event("legacy", cfg, client, store=ConversationStore(tmp_path / "db"))
    assert (folder / filename).read_text() == rendered


def test_retry_conflict_rechecks_without_overwriting_local_note(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from talos.cli import app

    db = tmp_path / "db"
    store = ConversationStore(db)
    note = tmp_path / "note.md"
    note.write_text("Important user edits")
    store.save_granola_conflict("poll:note:1", "note", "Granola/note.md", "old-hash")
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndb_path = "{db}"\n[vault]\npath = "{tmp_path}"\n')
    runner = CliRunner()
    missing = runner.invoke(app, ["granola", "retry-conflict", "missing.md", "--config", str(config)])
    assert missing.exit_code != 0
    assert len(store.granola_conflicts()) == 1
    result = runner.invoke(app, ["granola", "retry-conflict", "Granola/note.md", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert store.granola_conflicts() == []
    assert note.read_text() == "Important user edits"
    assert not store.event_is_claimed("poll:note:1")
