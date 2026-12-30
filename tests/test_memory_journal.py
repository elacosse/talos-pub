from pathlib import Path
from unittest.mock import patch

import pytest

from talos.conversation_store import ConversationStore
from talos.memory.state import MemoryDreamStateStore
from talos.memory.store import MemoryConflictError, MemoryStore


def test_interrupted_dream_commit_recovers_before_live_write(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    state = MemoryDreamStateStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    snapshot = memory.snapshot_scope("channel", "papers")
    index = memory._resolve_target("channel", "papers", "index")[0]
    topic = memory._resolve_target("channel", "papers", "notes.md")[0]
    from talos.memory import store as module

    actual_write = module._atomic_write
    attempts = 0

    def crash_after_first(target: Path, content: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("simulated crash")
        actual_write(target, content)

    with patch.object(module, "_atomic_write", side_effect=crash_after_first):
        with pytest.raises(OSError):
            memory.commit_dream_overlay("channel", "papers", snapshot, {index: "new", topic: "topic"}, 42)
    assert state.get_state("channel:papers") is None
    restored = MemoryStore(tmp_path, db_path=db)
    restored.append("channel", "extra", "papers", today="2026-01-01")
    assert restored.read("channel", "papers", "notes.md") == "topic"
    assert "new" in restored.read("channel", "papers")
    result = state.get_state("channel:papers")
    assert result is not None and result.last_message_id == 42


def test_recovery_preserves_external_edit_and_journal(tmp_path: Path, caplog, capsys) -> None:
    import sqlite3

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    with patch("talos.memory.store._atomic_write", side_effect=OSError("interrupted")), pytest.raises(OSError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {target: "dream"}, 5)
    target.write_text("manual edit")
    with pytest.raises(MemoryConflictError, match="changed during recovery"):
        MemoryStore(tmp_path, db_path=db).append("channel", "entry", "papers")
    assert target.read_text() == "manual edit"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM memory_dream_journal").fetchone()[0] == 1
    assert MemoryDreamStateStore(db).get_state("channel:papers") is None
    assert "dream" not in caplog.text
    assert "dream" not in capsys.readouterr().out


def test_recovery_finishes_deletion_and_removes_payload(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "topic", "papers", name="old.md")
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "old.md")[0]
    memory.commit_dream_overlay("channel", "papers", snapshot, {target: None}, 7)
    assert not target.exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM memory_dream_journal").fetchone()[0] == 0
    state = MemoryDreamStateStore(db).get_state("channel:papers")
    assert state is not None and state.last_message_id == 7


def test_recovery_finishes_pending_deletion_after_interruption(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    memory.write("channel", "topic", "papers", name="old.md")
    snapshot = memory.snapshot_scope("channel", "papers")
    index = memory._resolve_target("channel", "papers", "index")[0]
    topic = memory._resolve_target("channel", "papers", "old.md")[0]
    with patch("talos.memory.store._atomic_write", side_effect=OSError("interrupted")), pytest.raises(OSError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {index: "new", topic: None}, 11)
    assert topic.exists()
    memory.recover_scope("channel", "papers")
    assert index.read_text() == "new" and not topic.exists()
    state = MemoryDreamStateStore(db).get_state("channel:papers")
    assert state is not None and state.last_message_id == 11


def test_recovery_accepts_already_written_file_after_interruption(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    from talos.memory import store as module

    actual_write = module._atomic_write

    def crash_after_write(path: Path, content: str) -> None:
        actual_write(path, content)
        raise OSError("interrupted")

    with patch.object(module, "_atomic_write", side_effect=crash_after_write), pytest.raises(OSError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {target: "new"}, 8)
    memory.recover_scope("channel", "papers")
    assert target.read_text() == "new"
    state = MemoryDreamStateStore(db).get_state("channel:papers")
    assert state is not None and state.last_message_id == 8


def test_recovery_rejects_symlink_without_touching_target(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    with patch("talos.memory.store._atomic_write", side_effect=OSError("interrupted")), pytest.raises(OSError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {target: "new"}, 9)
    outside = tmp_path / "outside.md"
    outside.write_text("safe")
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(PermissionError, match="Symlinks"):
        memory.recover_scope("channel", "papers")
    assert outside.read_text() == "safe"


def test_recovery_rejects_journal_path_traversal(tmp_path: Path) -> None:
    import json
    import sqlite3

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    key = memory._scope_paths("channel", "papers")[2]
    payload = {
        "scope": "channel",
        "channel": "papers",
        "message_id": 1,
        "input_hash": "",
        "operations": [{"name": "../outside.md", "previous": None, "content": "private"}],
    }
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO memory_dream_journal VALUES (?, ?)", (key, json.dumps(payload)))
    with pytest.raises(ValueError, match="Memory note name"):
        memory.recover_scope("channel", "papers")
    assert not (tmp_path / "outside.md").exists()


def test_recovery_after_watermark_write_fails(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    memory.write("channel", "old", "papers", allow_overwrite_index=True)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER fail_state BEFORE INSERT ON memory_dream_state BEGIN SELECT RAISE(ABORT, 'test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {target: "new"}, 10)
    assert target.read_text() == "new"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM memory_dream_journal").fetchone()[0] == 1
        conn.execute("DROP TRIGGER fail_state")
    memory.recover_scope("channel", "papers")
    state = MemoryDreamStateStore(db).get_state("channel:papers")
    assert state is not None and state.last_message_id == 10


def test_global_journal_recovers_hash_before_live_write(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    snapshot = memory.snapshot_scope("global")
    target = memory._resolve_target("global", None, "index")[0]
    with patch("talos.memory.store._atomic_write", side_effect=OSError("interrupted")), pytest.raises(OSError):
        memory.commit_dream_overlay("global", None, snapshot, {target: "global"}, 0, "digest")
    memory.append("global", "extra", today="2026-01-01")
    state = MemoryDreamStateStore(db).get_state("global")
    assert state is not None and state.last_input_hash == "digest"
    assert "global" in memory.read("global")


def test_consistent_read_recovers_pending_channel_commit(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    with patch("talos.memory.store._atomic_write", side_effect=OSError("interrupted")), pytest.raises(OSError):
        memory.commit_dream_overlay("channel", "papers", snapshot, {target: "recovered"}, 12)
    assert memory.read_consistent("channel", "papers") == "recovered"


def test_journal_rejects_invalid_scope_and_target(tmp_path: Path) -> None:
    import json
    import sqlite3

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    key = memory._scope_paths("channel", "papers")[2]
    payload = {"scope": "global", "channel": None, "operations": []}
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO memory_dream_journal VALUES (?, ?)", (key, json.dumps(payload)))
    with pytest.raises(MemoryConflictError, match="scope"):
        memory.recover_scope("channel", "papers")
    with pytest.raises(ValueError, match="state database"):
        MemoryStore(tmp_path).commit_dream_overlay("global", None, {}, {}, 0)
    with pytest.raises(PermissionError, match="journal target"):
        MemoryStore(tmp_path, db_path=db).commit_dream_overlay("global", None, {}, {tmp_path / "wrong.md": "x"}, 0)


def test_recovery_detects_change_after_write(tmp_path: Path) -> None:
    from talos.memory import store as module

    db = tmp_path / "talos.db"
    ConversationStore(db)
    memory = MemoryStore(tmp_path, db_path=db)
    snapshot = memory.snapshot_scope("channel", "papers")
    target = memory._resolve_target("channel", "papers", "index")[0]
    actual_write = module._atomic_write

    def modify_after_write(path: Path, content: str) -> None:
        actual_write(path, content)
        path.write_text("external edit")

    with patch.object(module, "_atomic_write", side_effect=modify_after_write):
        with pytest.raises(MemoryConflictError, match="changed during recovery"):
            memory.commit_dream_overlay("channel", "papers", snapshot, {target: "dream"}, 1)
    assert target.read_text() == "external edit"
