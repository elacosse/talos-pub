from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.memory.store import MemoryStore, hash_channel_contents, validate_topic_name
from talos.vault import VaultSandbox


def test_memory_store_crud_and_topic_notes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    assert store.read("global") == ""
    assert store.list_notes("global") == {"scope": "global", "index_exists": False, "topics": []}
    assert store.list_notes("channel", "papers") == {"scope": "channel", "index_exists": False, "topics": []}

    assert store.append("global", "Prefer concise bullet summaries", today="2026-11-22") == "global.md"
    assert store.read("global") == "- [2026-11-22] Prefer concise bullet summaries\n"
    (tmp_path / "Agents/Memory/global.md").write_text("Header", encoding="utf-8")
    store.append("global", "- [2026-11-22] Already dated")
    assert store.read("global") == "Header\n- [2026-11-22] Already dated\n"

    with pytest.raises(PermissionError, match="memory_append"):
        store.write("global", "wiped")
    store.edit("global", "Header", "# Global")
    assert store.read("global").startswith("# Global\n")
    store.write("global", "# Rewritten\n", allow_overwrite_index=True)
    assert store.read("global") == "# Rewritten\n"

    assert store.write("channel", "# Zotero Notes\n", "papers", "zotero.md") == "zotero.md"
    assert store.read("channel", "papers", "zotero.md") == "# Zotero Notes\n"
    assert store.list_topics("channel", "papers") == ["zotero.md"]
    assert store.list_notes("channel", "papers")["topics"] == ["zotero.md"]
    store.edit("channel", "Zotero", "Paper", "papers", "zotero.md")
    assert store.read("channel", "papers", "zotero.md") == "# Paper Notes\n"
    assert store.delete("channel", "zotero.md", "papers") == "zotero.md"
    assert store.list_topics("channel", "papers") == []

    assert store.write("channel", "# Papers Index\n", "papers", "index") == "papers.md"
    assert store.read("channel", "papers", "index") == "# Papers Index\n"


def test_memory_store_validation_symlinks_and_error_paths(tmp_path: Path) -> None:
    with pytest.raises(PermissionError, match="escapes vault root"):
        MemoryStore(tmp_path, "../outside")

    store = MemoryStore(tmp_path)
    assert validate_topic_name("papers-catalog") == "papers-catalog.md"
    assert validate_topic_name("  papers_2026  ") == "papers_2026.md"
    for bad_name in (
        "",
        "../secret.md",
        "sub/note.md",
        "sub/note",
        "sub\\note.md",
        ".hidden.md",
        "notes.txt",
        "v1.2",
        "a..b.md",
    ):
        with pytest.raises(ValueError, match="Memory note name"):
            validate_topic_name(bad_name)

    with pytest.raises(ValueError, match="Memory scope"):
        store.list_notes("other")
    with pytest.raises(ValueError, match="Memory scope"):
        store.list_topics("other")
    with pytest.raises(ValueError, match="Invalid channel name"):
        store.read("channel", "../bad")
    with pytest.raises(ValueError, match="empty"):
        store.append("global", "   ")
    with pytest.raises(ValueError, match="old_text"):
        store.edit("global", "", "x")
    with pytest.raises(FileNotFoundError):
        store.read("global", name="missing.md")
    with pytest.raises(FileNotFoundError):
        store.edit("global", "a", "b", name="missing.md")
    with pytest.raises(FileNotFoundError):
        store.delete("global", "missing.md")
    with pytest.raises(PermissionError, match="index"):
        store.delete("global", "index")

    store.write("global", "hello\n", allow_overwrite_index=True)
    with pytest.raises(ValueError, match="Target text not found"):
        store.edit("global", "missing", "new")

    with patch("talos.memory.store.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            store.write("global", "new", allow_overwrite_index=True)

    # Cross-scope symlink inside memory_root is rejected and omitted from listing.
    chan_dir = tmp_path / "Agents/Memory/channels/chanA"
    chan_dir.mkdir(parents=True, exist_ok=True)
    (chan_dir / "leak.md").symlink_to(tmp_path / "Agents/Memory/global.md")
    assert store.list_topics("channel", "chanA") == []
    with pytest.raises(PermissionError, match="Symlinks"):
        store.read("channel", "chanA", "leak.md")
    with pytest.raises(PermissionError, match="Symlinks"):
        store.delete("channel", "leak.md", "chanA")

    # Escaping resolved path check (defensive guard).
    with patch.object(Path, "resolve", return_value=tmp_path.parent / "escaped.md"):
        with pytest.raises(PermissionError, match="escapes"):
            store._assert_contained(tmp_path / "Agents/Memory/global.md", tmp_path / "Agents/Memory")


def test_memory_store_bounded_rendering_and_channel_hash(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    assert store.render_bounded_index("global", max_lines=10, max_chars=200) == ("", False)

    lines = "\n".join(f"line-{i}" for i in range(1, 15))
    store.write("global", lines, allow_overwrite_index=True)
    text, truncated = store.render_bounded_index("global", max_lines=5, max_chars=200)
    assert truncated is True
    assert text.splitlines() == ["line-1", "line-2", "line-3", "line-4", "line-5"]

    text2, truncated2 = store.render_bounded_index("global", max_lines=50, max_chars=12)
    assert truncated2 is True
    assert len(text2) <= 12

    text3, truncated3 = store.render_bounded_index("global", max_lines=50, max_chars=500)
    assert truncated3 is False
    assert text3 == lines

    h1 = hash_channel_contents({"papers": "a", "general": "b"})
    h2 = hash_channel_contents({"general": "b", "papers": "a"})
    assert h1 == h2
    assert hash_channel_contents({"papers": "a2", "general": "b"}) != h1


def test_memory_store_transactional_overlay_and_conflict_detection(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.write("global", "# V1\n", allow_overwrite_index=True)
    store.write("global", "old topic\n", name="old.md")

    overlay: dict[Path, str | None] = {}

    # Overlay mutations stay in memory until commit.
    with pytest.raises(PermissionError, match="memory_append"):
        store.write("global", "nope", overlay=overlay)
    store.edit("global", "V1", "V2", overlay=overlay)
    store.append("global", "overlay note", today="2026-11-22", overlay=overlay)
    store.write("global", "new topic\n", name="fresh.md", overlay=overlay)
    store.delete("global", "old.md", overlay=overlay)
    assert store.list_topics("global", overlay=overlay) == ["fresh.md"]
    assert "overlay note" in store.read("global", overlay=overlay)
    assert store.read("global") == "# V1\n"  # disk untouched before commit!

    # Overlay error branches.
    with pytest.raises(FileNotFoundError):
        store.edit("global", "a", "b", name="missing.md", overlay=overlay)
    with pytest.raises(ValueError, match="Target text not found"):
        store.edit("global", "absent", "b", overlay=overlay)
    with pytest.raises(FileNotFoundError):
        store.delete("global", "old.md", overlay=overlay)


def test_vault_sandbox_blocks_generic_tools_from_memory_dir(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.write("global", "secret global memory\n", allow_overwrite_index=True)
    store.write("channel", "secret channel memory\n", "papers", allow_overwrite_index=True)
    (tmp_path / "Notes").mkdir()
    (tmp_path / "Notes/public.md").write_text("visible note\n", encoding="utf-8")

    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    assert sandbox.list_files() == ["Notes/public.md"]
    assert sandbox.search_vault("secret") == []
    with pytest.raises(PermissionError):
        sandbox.read_file("Agents/Memory/global.md")
    with pytest.raises(PermissionError):
        sandbox.write_file("Agents/Memory/global.md", "hacked")
    with pytest.raises(PermissionError):
        sandbox.edit_file("Agents/Memory/channels/papers.md", "secret", "x")
    with pytest.raises(PermissionError):
        sandbox.append_file("Agents/Memory/global.md", "extra")
