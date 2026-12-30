from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from talos.agent import (
    AgentRunner,
    ConversationStore,
    build_runtime_context,
    build_system_prompt,
    execute_tool,
)
from talos.cli import app, cli
from talos.config import (
    AgentConfig,
    ChannelConfig,
    Config,
    GranolaConfig,
    StorageConfig,
    TelegramConfig,
    TranscriptionConfig,
    VaultConfig,
    load_channels,
    load_config,
    normalize_rel_path,
)
from talos.granola import (
    GranolaClient,
    granola_poll_loop,
    render_granola_markdown,
    slugify_title,
    sync_recent_granola_notes,
)
from talos.papers.zotero import ZoteroClient, _markdown_to_zotero_html
from talos.service import (
    MessageDebouncer,
    TelegramRouter,
    chunk_telegram_message,
    is_within_active_hours,
    run_service,
    transcribe_audio,
)
from talos.vault import VaultSandbox, _path_matches_prefix, stamp_updated_frontmatter


def _make_vault(tmp_path: Path) -> VaultConfig:
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True, exist_ok=True)
    return VaultConfig(
        path=vault_root,
        channels_dir=".agents/channels",
        skills_dir=".agents/skills",
        attachments_dir="DataLake/imgs",
    )


def test_normalize_and_prefix_matching() -> None:
    assert normalize_rel_path("  /HealthFoodSport/Log.md/ ") == "HealthFoodSport/Log.md"
    assert normalize_rel_path(".") == ""
    assert normalize_rel_path("") == ""
    assert _path_matches_prefix("HealthFoodSport/Log.md", "*")
    assert _path_matches_prefix("HealthFoodSport/Log.md", "")
    assert _path_matches_prefix("HealthFoodSport/Log.md", "HealthFoodSport")
    assert not _path_matches_prefix("HealthFoodSportOther/Log.md", "HealthFoodSport")


def test_stamp_updated_frontmatter() -> None:
    note = "---\ncreated: 2026-01-01\nupdated: 2026-01-01\ngenerated-by: Human\ntags: [test]\n---\n\n# Hello\n"
    stamped = stamp_updated_frontmatter(note, today_str="2026-10-27")
    assert "updated: 2026-10-27" in stamped
    assert "generated-by: Human-AI" in stamped
    # No frontmatter
    assert stamp_updated_frontmatter("# Just Title", today_str="2026-10-27") == "# Just Title"
    # Unclosed frontmatter
    assert stamp_updated_frontmatter("---\nupdated: 2026-01-01\n# No closing", today_str="2026-10-27").startswith("---")
    # Frontmatter without updated key
    no_updated = "---\ncreated: 2026-01-01\n---\nBody"
    assert stamp_updated_frontmatter(no_updated, today_str="2026-10-27") == no_updated


def test_load_config_and_channels(tmp_path: Path) -> None:
    missing_cfg = load_config(tmp_path / "does_not_exist.toml")
    assert missing_cfg.agent.backend == "openai"

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    # When channels_dir doesn't exist yet
    vcfg_empty = VaultConfig(path=vault_dir)
    assert load_channels(vcfg_empty) == {}

    channels_root = vault_dir / "Agents" / "Channels"
    channels_root.mkdir(parents=True)
    (channels_root / "README.txt").write_text("ignore file", encoding="utf-8")
    (channels_root / "empty_dir").mkdir()

    health_dir = channels_root / "health"
    health_dir.mkdir()
    (health_dir / "channel.yaml").write_text(
        "title: Health\ntopic_id: 42\nbot_token_env: HEALTH_TOKEN\n"
        "heartbeat:\n  interval_hours: 4\n  active_hours: '08:30-21:00'\n"
        "exclude_folders:\n  - Finance\nskills:\n  - examen\n",
        encoding="utf-8",
    )
    (health_dir / "SYSTEM.md").write_text("Track workouts.", encoding="utf-8")

    legacy_dir = channels_root / "legacy"
    legacy_dir.mkdir()
    (legacy_dir / "channel.yaml").write_text(
        "title: Legacy\nfolders:\n  - '*'\n",
        encoding="utf-8",
    )

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f"""
[storage]
db_path = "custom.db"

[vault]
path = "{vault_dir.as_posix()}"
ignore_folders = ["NoAINotes"]

[agent]
backend = "openai"
model = "gpt-4o-mini"
base_url = "http://localhost:8000/v1"

[transcription]
backend = "local"
model = "base"
device = "cpu"

[telegram]
allowed_user_id = 999
chat_id = -1001

[granola]
allowed_folder_ids = ["fol_1"]
save_folder = "Meetings"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.storage.db_path == "custom.db"
    assert cfg.agent.base_url == "http://localhost:8000/v1"
    assert cfg.telegram.allowed_user_id == 999
    assert cfg.granola.allowed_folder_ids == ["fol_1"]

    channels = load_channels(cfg.vault)
    assert "health" in channels
    ch = channels["health"]
    assert ch.title == "Health"
    assert ch.topic_id == 42
    assert ch.bot_token_env == "HEALTH_TOKEN"
    assert ch.skills == ["examen"]
    assert ch.system_prompt == "Track workouts."
    assert ch.heartbeat_interval_hours == 4.0
    assert ch.heartbeat_active_hours == "08:30-21:00"

    assert "legacy" in channels
    assert channels["legacy"].heartbeat_interval_hours is None


def test_vault_sandbox_permissions_and_crud(tmp_path: Path) -> None:
    vcfg = _make_vault(tmp_path)
    (vcfg.path / "NoAINotes").mkdir(parents=True)
    (vcfg.path / "NoAINotes" / "Secret.md").write_text("Top secret", encoding="utf-8")
    (vcfg.path / "Finance" / "MoneySensitive").mkdir(parents=True)
    (vcfg.path / "Finance" / "MoneySensitive" / "Bank.md").write_text("1234", encoding="utf-8")
    (vcfg.path / "Finance" / "Budget.md").write_text("Public budget", encoding="utf-8")
    (vcfg.path / "HealthFoodSport").mkdir(parents=True)
    (vcfg.path / "HealthFoodSport" / ".DS_Store").write_text("junk", encoding="utf-8")
    (vcfg.path / ".obsidian").mkdir(parents=True)
    (vcfg.path / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    (vcfg.path / ".agents" / "channels" / "health").mkdir(parents=True)
    (vcfg.path / ".agents" / "channels" / "health" / "channel.yaml").write_text("title: H", encoding="utf-8")
    (vcfg.path / ".agents" / "skills" / "examen").mkdir(parents=True)
    (vcfg.path / ".agents" / "skills" / "examen" / "SKILL.md").write_text("# Examen Skill", encoding="utf-8")

    scoped_ch = ChannelConfig(
        name="health",
        title="Health",
        skills=["examen", "missing"],
    )
    sandbox = VaultSandbox(vcfg, scoped_ch)

    # Symlinks within the vault remain accessible; escapes remain blocked.
    (vcfg.path / "HealthFoodSport" / "Link.md").symlink_to(vcfg.path / "NoAINotes" / "Secret.md")
    assert "HealthFoodSport/Link.md" in sandbox.list_files()
    (vcfg.path / "HealthFoodSport" / "Link.md").unlink()

    # Empty path & escaping vault root
    with pytest.raises(PermissionError):
        sandbox.resolve_path("")
    with pytest.raises(PermissionError):
        sandbox.resolve_path("../../etc/passwd")
    assert sandbox.read_file("NoAINotes/Secret.md") == "Top secret"
    assert sandbox.read_file("Finance/Budget.md") == "Public budget"
    with pytest.raises(PermissionError):
        sandbox.write_file(".agents/channels/health/channel.yaml", "title: changed")

    # Skills are readable even in scoped channels
    assert sandbox.read_file(".agents/skills/examen/SKILL.md") == "# Examen Skill"
    skills = sandbox.load_skills()
    assert len(skills) == 1
    assert skills[0].name == "examen"

    # Empty tree initially
    assert "Finance/Budget.md" in sandbox.build_file_tree()

    # Write, read, edit, append, move inside allowed folder
    sandbox.write_file(
        "HealthFoodSport/Workout.md",
        "---\ncreated: 2026-01-01\nupdated: 2026-01-01\n---\n\nSquats: 100kg\n",
    )
    assert "Squats: 100kg" in sandbox.read_file("HealthFoodSport/Workout.md")
    assert sandbox.read_file("HealthFoodSport/Workout.md", start_line=2, end_line=3) == (
        "created: 2026-01-01\nupdated: 2026-01-01\n"
    )
    assert sandbox.read_file("HealthFoodSport/Workout.md", start_line=6) == "Squats: 100kg\n"
    assert sandbox.read_file("HealthFoodSport/Workout.md", end_line=1) == "---\n"
    (vcfg.path / "HealthFoodSport" / "bin.dat").write_bytes(b"\x80\xbf\xfe\xff")
    with pytest.raises(ValueError, match="Binary file cannot be read as text"):
        sandbox.read_file("HealthFoodSport/bin.dat")
    (vcfg.path / "HealthFoodSport" / "bin.dat").unlink()

    sandbox.edit_file("HealthFoodSport/Workout.md", "100kg", "105kg")
    edited = sandbox.read_file("HealthFoodSport/Workout.md")
    assert "105kg" in edited
    assert "updated: 2026-01-01" not in edited

    with pytest.raises(ValueError):
        sandbox.edit_file("HealthFoodSport/Workout.md", "nonexistent", "110kg")
    # Trailing-whitespace tolerant line-level match (e.g. YAML `pain_level:` vs `pain_level: `)
    sandbox.write_file(
        "HealthFoodSport/Frontmatter.md",
        '---\npain_level:\npain_notes: ""\ndup:\ndup:\n---\n',
    )
    sandbox.edit_file(
        "HealthFoodSport/Frontmatter.md",
        'pain_level: \npain_notes: ""',
        'pain_level: 0\npain_notes: "fine"',
    )
    fm_text = sandbox.read_file("HealthFoodSport/Frontmatter.md")
    assert 'pain_level: 0\npain_notes: "fine"\n' in fm_text
    sandbox.edit_file(
        "HealthFoodSport/Frontmatter.md",
        "pain_level: 0 \n",
        "pain_level: 1\n",
    )
    assert 'pain_level: 1\npain_notes: "fine"\n' in sandbox.read_file("HealthFoodSport/Frontmatter.md")
    # Ambiguous trailing-whitespace fallback still fails safely
    with pytest.raises(ValueError, match="Target text not found"):
        sandbox.edit_file("HealthFoodSport/Frontmatter.md", "dup: ", "dup: 1")
    with pytest.raises(FileNotFoundError):
        sandbox.edit_file("HealthFoodSport/Missing.md", "a", "b")
    with pytest.raises(FileNotFoundError):
        sandbox.read_file("HealthFoodSport/Missing.md")

    # Edit non-markdown file
    sandbox.write_file("HealthFoodSport/notes.txt", "line1")
    sandbox.edit_file("HealthFoodSport/notes.txt", "line1", "line2")
    sandbox.append_file("HealthFoodSport/notes.txt", "line3")
    assert "line2\nline3" in sandbox.read_file("HealthFoodSport/notes.txt")

    # Append to existing markdown and new file
    sandbox.append_file("HealthFoodSport/Workout.md", "Bench: 80kg")
    assert "Bench: 80kg" in sandbox.read_file("HealthFoodSport/Workout.md")
    sandbox.append_file("HealthFoodSport/NewLog.md", "First line\n")
    assert sandbox.read_file("HealthFoodSport/NewLog.md") == "First line\n"

    # Move file
    moved = sandbox.move_file("HealthFoodSport/NewLog.md", "HealthFoodSport/Archive/NewLog.md")
    assert moved == "HealthFoodSport/Archive/NewLog.md"
    with pytest.raises(FileNotFoundError):
        sandbox.move_file("HealthFoodSport/NewLog.md", "HealthFoodSport/Other.md")

    # List & tree & search
    files = sandbox.list_files()
    assert "HealthFoodSport/Workout.md" in files
    assert sandbox.list_files(max_files=1) == [files[0]]
    assert sandbox.list_files(subpath="NonExistentSub") == []
    assert "NoAINotes/Secret.md" in sandbox.list_files(subpath="NoAINotes")
    assert "- HealthFoodSport/Workout.md" in sandbox.build_file_tree()

    # Search vault: empty query, filename match, content match, binary/non-text skip, max_results
    (vcfg.path / "HealthFoodSport" / "image.png").write_bytes(b"\x89PNG\r\n")
    (vcfg.path / "HealthFoodSport" / "bad.md").write_bytes(b"\xff\xfe\x00\x00invalid-utf8")
    assert sandbox.search_vault("   ") == []
    assert len(sandbox.search_vault("Workout", max_results=1)) == 1
    assert len(sandbox.search_vault("Workout", max_results=10)) == 1
    content_hits = sandbox.search_vault("105kg", max_results=1)
    assert len(content_hits) == 1
    assert "105kg" in content_hits[0]["snippet"]
    assert sandbox.search_vault("definitely-not-present-anywhere") == []

    # Default channel scope test (no channel-specific exclusions)
    default_ch = ChannelConfig(name="general", title="General")
    w_sandbox = VaultSandbox(vcfg, default_ch)
    assert w_sandbox.read_file("Finance/Budget.md") == "Public budget"
    assert w_sandbox.read_file("Finance/MoneySensitive/Bank.md") == "1234"
    with pytest.raises(PermissionError):
        w_sandbox.read_file(".agents/channels/health/channel.yaml")


def test_fetch_url(tmp_path: Path) -> None:
    vcfg = _make_vault(tmp_path)
    (vcfg.path / "HealthFoodSport").mkdir(parents=True)
    (vcfg.path / "Finance").mkdir(parents=True)
    (vcfg.path / "NoAINotes").mkdir(parents=True)

    scoped_ch = ChannelConfig(
        name="health",
        title="Health",
    )
    sandbox = VaultSandbox(vcfg, scoped_ch)

    with pytest.raises(ValueError):
        sandbox.fetch_url("ftp://example.com")
    with pytest.raises(PermissionError):
        sandbox.fetch_url("http://localhost:8000/secret")
    with pytest.raises(PermissionError):
        sandbox.fetch_url("http://127.0.0.1/admin")
    with pytest.raises(PermissionError):
        sandbox.fetch_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(PermissionError):
        sandbox.fetch_url("http:///no-host")
    # Public IP literal allowed
    with patch("talos.papers.download.safe_get", return_value=("https://93.184.216.34", "text/html", b"ok")):
        assert "ok" in sandbox.fetch_url("https://93.184.216.34/index.html")

    html_body = b"<html><head><script>evil()</script></head><body><h1>Title</h1><p>Hello &amp; world</p></body></html>"
    with patch("talos.papers.download.safe_get", return_value=("https://example.com/article", "text/html", html_body)):
        fetched = sandbox.fetch_url("https://example.com/article")
    assert '<untrusted_web_content url="https://example.com/article">' in fetched
    assert "Title Hello & world" in fetched
    assert "evil()" not in fetched


def test_conversation_store_and_tools(tmp_path: Path) -> None:
    db_path = tmp_path / "talos.db"
    store = ConversationStore(db_path)

    assert store.get_epoch("health") == 0
    store.add_message("health", "user", "Ran 5km in 24 minutes")
    store.add_message("health", "assistant", "Logged your 5km run!")
    recent = store.get_recent_messages("health")
    assert len(recent) == 2

    # Increment epoch (/new) clears recent context but keeps FTS5 history searchable
    new_epoch = store.increment_epoch("health")
    assert new_epoch == 1
    assert store.get_recent_messages("health") == []
    assert store.search_history("health", "   ") == []
    hits = store.search_history("health", "5km")
    assert len(hits) == 2
    assert "5km" in hits[0]["content"]

    # Webhook deduplication
    assert store.claim_webhook_event("evt_1", "note.generated", "note_1") is True
    assert store.claim_webhook_event("evt_1", "note.generated", "note_1") is False

    # Tool execution
    vcfg = _make_vault(tmp_path)
    (vcfg.path / ".agents" / "skills" / "examen").mkdir(parents=True)
    (vcfg.path / ".agents" / "skills" / "examen" / "SKILL.md").write_text("Daily reflection.", encoding="utf-8")
    ch = ChannelConfig(
        name="health",
        title="Health",
        skills=["examen"],
        system_prompt="Focus on endurance.",
    )
    sandbox = VaultSandbox(vcfg, ch)

    prompt = build_system_prompt(sandbox)
    context = build_runtime_context(sandbox, now_str="Monday, 2026-10-27 09:00 HKT")
    assert prompt == "Focus on endurance."
    assert "Monday, 2026-10-27 09:00 HKT" in context
    assert "Excluded Vault Folders" not in context
    assert "Daily reflection." in context

    assert "Wrote" in execute_tool(
        sandbox, store, "write_file", {"rel_path": "HealthFoodSport/Run.md", "content": "5km"}
    )
    assert execute_tool(sandbox, store, "read_file", {"rel_path": "HealthFoodSport/Run.md"}) == "5km"
    assert (
        execute_tool(
            sandbox, store, "read_file", {"rel_path": "HealthFoodSport/Run.md", "start_line": 1, "end_line": 1}
        )
        == "5km"
    )
    assert "Edited" in execute_tool(
        sandbox,
        store,
        "edit_file",
        {"rel_path": "HealthFoodSport/Run.md", "old_text": "5km", "new_text": "10km"},
    )
    assert "Appended" in execute_tool(
        sandbox, store, "append_file", {"rel_path": "HealthFoodSport/Run.md", "text": "Felt great"}
    )
    assert "HealthFoodSport/Run.md" in execute_tool(sandbox, store, "list_files", {"subpath": ""})
    assert "HealthFoodSport/Run.md" in execute_tool(sandbox, store, "search_vault", {"query": "10km"})
    assert "5km" in execute_tool(sandbox, store, "search_history", {"query": "5km"})
    assert "Moved" in execute_tool(
        sandbox,
        store,
        "move_file",
        {"src_rel_path": "HealthFoodSport/Run.md", "dst_rel_path": "HealthFoodSport/Run2.md"},
    )
    with patch.object(sandbox, "fetch_url", return_value="<untrusted_web_content>ok</untrusted_web_content>"):
        assert "untrusted_web_content" in execute_tool(sandbox, store, "fetch_url", {"url": "https://example.com"})
    assert "Unknown tool" in execute_tool(sandbox, store, "nonexistent", {})
    miss_status: list[bool] = []
    assert "File not found" in execute_tool(
        sandbox, store, "read_file", {"rel_path": "NoAINotes/Secret.md"}, status_out=miss_status
    )
    assert miss_status == [False]
    err_status: list[bool] = []
    assert "Error:" in execute_tool(sandbox, store, "read_file", {"rel_path": "../escape.md"}, status_out=err_status)
    assert err_status == [True]


def test_agent_runner_openai_and_cli(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    vcfg = _make_vault(tmp_path)
    sandbox = VaultSandbox(vcfg, ChannelConfig(name="health", title="Health"))

    # OpenAI runner with tool call followed by final message
    tc = SimpleNamespace(
        type="function_call",
        call_id="call_1",
        name="write_file",
        arguments=json.dumps({"rel_path": "HealthFoodSport/Note.md", "content": "Saved via tool"}),
    )
    first_resp = SimpleNamespace(status="completed", output=[tc], output_text="")
    second_resp = SimpleNamespace(status="completed", output=[], output_text="Done saving!")
    mock_openai = MagicMock()
    mock_openai.responses.create.side_effect = [first_resp, second_resp]

    runner = AgentRunner(AgentConfig(backend="openai", model="gpt-4o"), store, openai_client=mock_openai)
    reply = runner.run_turn(sandbox, "Save a note")
    assert reply == "Done saving!"
    assert sandbox.read_file("HealthFoodSport/Note.md") == "Saved via tool"

    # Bad JSON in tool arguments + max_steps exhaustion
    bad_tc = SimpleNamespace(type="function_call", call_id="call_bad", name="list_files", arguments="{invalid json")
    loop_resp = SimpleNamespace(status="completed", output=[bad_tc], output_text="")
    mock_openai.responses.create.side_effect = [loop_resp, loop_resp, second_resp]
    exhausted = runner.run_turn(sandbox, "Loop forever", max_steps=2)
    assert "Tool-step limit reached" in exhausted

    # Default OpenAI client instantiation when openai_client is None
    default_runner = AgentRunner(AgentConfig(backend="openai", model="gpt-4o"), store)
    with patch("talos.agent.OpenAI") as mock_cls:
        default_runner._get_openai_client()
        mock_cls.assert_called_once()

    # OpenAI run_heartbeat (silent vs proactive outreach)
    silent_resp = SimpleNamespace(status="completed", output=[], output_text="[SILENT]")
    outreach_resp = SimpleNamespace(status="completed", output=[], output_text="How is your left hip feeling today?")
    mock_openai.responses.create.side_effect = [silent_resp, outreach_resp]
    assert runner.run_heartbeat(sandbox, "Check-in") is None
    assert runner.run_heartbeat(sandbox, "Check-in") == "How is your left hip feeling today?"


def test_transcription(tmp_path: Path) -> None:
    audio_file = tmp_path / "voice.ogg"
    audio_file.write_bytes(b"OggS-fake")

    mock_client = MagicMock()
    mock_client.audio.transcriptions.create.return_value = SimpleNamespace(text="  Hello from voice note ")
    text = transcribe_audio(
        audio_file,
        TranscriptionConfig(backend="openai", model="gpt-4o-mini-transcribe"),
        openai_client=mock_client,
    )
    assert text == "Hello from voice note"

    fake_fw = MagicMock()
    fake_fw.WhisperModel.return_value.transcribe.return_value = (
        [SimpleNamespace(text="Local "), SimpleNamespace(text="whisper")],
        None,
    )
    with patch("talos.service.importlib.import_module", return_value=fake_fw):
        local_text = transcribe_audio(audio_file, TranscriptionConfig(backend="local", model="tiny"))
        assert local_text == "Local whisper"

    with pytest.raises(ValueError):
        transcribe_audio(audio_file, TranscriptionConfig(backend="invalid"))


def test_granola_client_and_webhook_endpoint(tmp_path: Path) -> None:
    rate_limited_once = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal rate_limited_once
        if not rate_limited_once and request.url.path == "/v1/folders":
            rate_limited_once = True
            return httpx.Response(429, headers={"Retry-After": "0.001"})
        if request.url.path == "/v1/folders":
            if request.url.params.get("cursor") == "c2":
                return httpx.Response(200, json={"folders": [{"id": "fol_2", "name": "Personal"}], "hasMore": False})
            return httpx.Response(
                200, json={"folders": [{"id": "fol_1", "name": "Work"}], "hasMore": True, "cursor": "c2"}
            )
        if request.url.path == "/v1/notes" and request.method == "GET":
            if request.url.params.get("cursor") == "nc2":
                return httpx.Response(200, json={"notes": [{"id": "note_2", "title": "1:1 Meeting"}], "hasMore": False})
            return httpx.Response(
                200,
                json={"notes": [{"id": "note_1", "title": "1:1 Meeting"}], "hasMore": True, "cursor": "nc2"},
            )
        if request.url.path == "/v1/webhook-endpoints":
            return httpx.Response(200, json={"id": "wh_1", "secret": "whsec_abc"})
        if request.url.path == "/v1/notes/note_large" and request.url.params.get("include") == "transcript":
            return httpx.Response(413, json={"error": "too large"})
        if request.url.path == "/v1/notes/note_large":
            return httpx.Response(
                200,
                json={
                    "id": "note_large",
                    "title": "Q4 Strategy Sync!",
                    "created_at": "2026-10-27T09:00:00Z",
                    "summary_markdown": "- Decided on roadmap",
                    "folder_membership": [{"id": "fol_1", "name": "Work"}],
                },
            )
        if request.url.path == "/v1/notes/note_large/transcript":
            return httpx.Response(
                200,
                json={
                    "transcript": [
                        {"speaker": {"source": "microphone", "attribution": "me"}, "text": "Let's ship Talos."},
                        {"speaker": {"source": "speaker", "name": "Dina"}, "text": "Sounds great."},
                        {"speaker": {"source": "speaker"}, "text": "Other speaker."},
                        "Raw segment",
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "id": request.url.path.rsplit("/", 1)[-1],
                "title": "1:1 Meeting",
                "created_at": "2026-10-27T09:00:00Z",
                "summary_markdown": "Quick sync",
                "transcript": "Plain text transcript\nLine 2",
            },
        )

    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)
    g_client = GranolaClient(api_key="test_key", http_client=http_client)

    assert len(g_client.list_folders()) == 2
    assert len(g_client.list_notes(limit=1, folder_id="fol_1")) == 1
    assert len(g_client.list_notes()) == 2

    note_large = g_client.fetch_note_with_transcript("note_large")
    fname, md = render_granola_markdown(note_large)
    assert fname == "2026-10-27-q4-strategy-sync.md"
    assert "> [!abstract]- Full Transcript" in md
    assert "> **Me**: Let's ship Talos." in md
    assert "> **Dina**: Sounds great." in md
    assert "> **speaker**: Other speaker." in md
    assert 'granola_folder: "Work"' in md
    assert "> Raw segment" in md

    note_1 = g_client.fetch_note_with_transcript("note_1")
    _, md_plain = render_granola_markdown(note_1)
    assert "> Plain text transcript" in md_plain
    _, md_edge = render_granola_markdown(
        {"id": "n_edge", "title": "Edge", "transcript": [{"speaker": "A", "text": ""}, "   "]}
    )
    assert "*(No transcript segments)*" in md_edge
    _, md_non_list = render_granola_markdown({"id": "n_num", "title": "Num", "transcript": 123})
    assert "*(No transcript segments)*" in md_non_list
    assert slugify_title("!!!") == "meeting"

    # Also test default httpx.Client paths in GranolaClient
    mock_ok = MagicMock()
    mock_ok.status_code = 200
    mock_ok.raise_for_status = MagicMock()
    mock_ok.json.return_value = {"folders": [], "id": "wh_2"}
    with patch("talos.service.httpx.Client") as mock_httpx:
        ctx = mock_httpx.return_value.__enter__.return_value
        ctx.get.return_value = mock_ok
        g_default = GranolaClient(api_key="k")
        assert g_default.list_folders() == []
        assert g_default.fetch_note_with_transcript("n2")["id"] == "wh_2"

    # End-to-end Granola polling & markdown rendering test
    vcfg = _make_vault(tmp_path)
    cfg = Config(
        storage=StorageConfig(db_path=str(tmp_path / "talos.db")),
        vault=vcfg,
        agent=AgentConfig(backend="openai", model="gpt-4o"),
        transcription=TranscriptionConfig(),
        telegram=TelegramConfig(allowed_user_id=123, chat_id=-100),
        granola=GranolaConfig(save_folder="Meetings"),
    )
    store = ConversationStore(cfg.storage.db_path)
    from talos.granola import process_granola_event

    process_granola_event("note_large", cfg, g_client)
    saved_note_file = vcfg.path / "Meetings" / "2026-10-27-q4-strategy-sync.md"
    assert saved_note_file.is_file()
    assert "generated-by: AI" in saved_note_file.read_text(encoding="utf-8")

    # Test same-day same-title collision disambiguation
    process_granola_event("note_1", cfg, g_client)
    process_granola_event("note_2", cfg, g_client)
    assert (vcfg.path / "Meetings" / "2026-10-27-1-1-meeting.md").is_file()
    assert (vcfg.path / "Meetings" / "2026-10-27-1-1-meeting-te_2.md").is_file()

    assert store.claim_webhook_event("evt_100", "note.polled", "note_large") is True
    assert store.claim_webhook_event("evt_100", "note.polled", "note_large") is False

    # Test sync_recent_granola_notes and granola_poll_loop
    with patch.object(
        g_client,
        "list_notes",
        return_value=[{"id": ""}, {"id": "note_1", "updated_at": "2026-10-27T10:00:00Z"}],
    ):
        assert len(sync_recent_granola_notes(cfg, store, g_client)) == 1
        assert sync_recent_granola_notes(cfg, store, g_client) == []

    with (
        patch.object(g_client, "list_notes", return_value=[{"id": "note_err", "updated_at": "t1"}]),
        patch("talos.granola.process_granola_event", side_effect=RuntimeError("fail")),
        pytest.raises(RuntimeError),
    ):
        sync_recent_granola_notes(cfg, store, g_client)

    poll_ticks = 0

    async def fake_poll_sleep(_sec: float) -> None:
        nonlocal poll_ticks
        poll_ticks += 1
        if poll_ticks >= 2:
            raise asyncio.CancelledError()

    with (
        patch("talos.service.asyncio.sleep", side_effect=fake_poll_sleep),
        patch("talos.granola.sync_recent_granola_notes", return_value=[]),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(cfg, store, g_client, interval_seconds=0.01))

    cfg.granola.poll_interval_minutes = 2
    with (
        patch("talos.service.asyncio.sleep", side_effect=asyncio.CancelledError) as sleep_mock,
        patch("talos.granola.sync_recent_granola_notes", return_value=[]),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(cfg, store, g_client))
    sleep_mock.assert_awaited_once_with(120)

    cfg.granola.poll_interval_minutes = 0
    with patch("talos.granola.sync_recent_granola_notes") as sync_mock:
        asyncio.run(granola_poll_loop(cfg, store, g_client))
    sync_mock.assert_not_called()

    poll_ticks = 0
    g_no_key = GranolaClient(api_key="", http_client=http_client)
    with (
        patch("talos.service.asyncio.sleep", side_effect=fake_poll_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(granola_poll_loop(cfg, store, g_no_key, interval_seconds=0.01))


def test_telegram_router_debouncer_and_chunking(tmp_path: Path) -> None:
    assert chunk_telegram_message("   ") == ["(empty response)"]
    assert chunk_telegram_message("short") == ["short"]
    long_msg = ("Line one\n" * 600).strip()
    chunks = chunk_telegram_message(long_msg, max_len=100)
    assert all(len(c) <= 100 for c in chunks)
    no_newline = "a" * 250
    assert len(chunk_telegram_message(no_newline, max_len=100)) == 3

    # Debouncer test
    flushed: list[tuple[str, str]] = []

    async def on_flush(ch: str, text: str) -> None:
        flushed.append((ch, text))

    async def run_debounce() -> None:
        debouncer = MessageDebouncer(on_flush, debounce_seconds=0.02)
        assert debouncer.get_lock("health") is debouncer.get_lock("health")
        await debouncer.enqueue("health", "https://example.com")
        await debouncer.enqueue("health", "Check out this article")
        await asyncio.sleep(0.06)
        # Exercise empty buffer branch
        debouncer._buffers["empty"] = []
        await debouncer._flush_after_delay("empty")

    asyncio.run(run_debounce())
    assert flushed == [("health", "https://example.com\nCheck out this article")]

    # Back-to-back messages arriving while a turn is running must not cancel the active turn
    completed_turns: list[str] = []

    async def run_inflight_debounce() -> None:
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def slow_handler(_ch: str, text: str) -> None:
            if text == "paper-1":
                first_started.set()
                await release_first.wait()
            completed_turns.append(text)

        debouncer = MessageDebouncer(slow_handler, debounce_seconds=0.01)
        await debouncer.enqueue("papers", "paper-1")
        await first_started.wait()
        await debouncer.enqueue("papers", "paper-2")
        await asyncio.sleep(0.03)
        release_first.set()
        await asyncio.sleep(0.03)

    asyncio.run(run_inflight_debounce())
    assert completed_turns == ["paper-1", "paper-2"]

    # TelegramRouter test
    vcfg = _make_vault(tmp_path)
    ch_dir = vcfg.path / ".agents" / "channels" / "health"
    ch_dir.mkdir(parents=True)
    (ch_dir / "channel.yaml").write_text(
        "title: Health\ntopic_id: 55\nbot_token_env: HEALTH_BOT\nexclude_folders:\n  - Finance\n",
        encoding="utf-8",
    )
    cfg = Config(
        storage=StorageConfig(db_path=str(tmp_path / "talos.db")),
        vault=vcfg,
        telegram=TelegramConfig(allowed_user_id=777, chat_id=-100),
    )
    store = ConversationStore(cfg.storage.db_path)
    mock_openai = MagicMock()
    mock_openai.responses.create.return_value = SimpleNamespace(
        status="completed", output=[], output_text="Logged photo!"
    )
    runner = AgentRunner(cfg.agent, store, openai_client=mock_openai)
    router = TelegramRouter(cfg, store, runner, debounce_seconds=0.01)

    assert router.is_authorized(777) is True
    assert router.is_authorized(111) is False
    router_zero = TelegramRouter(Config(), store, runner)
    assert router_zero.is_authorized(0) is False

    assert router.resolve_channel(topic_id=55) is not None
    assert router.resolve_channel(bot_token_env="HEALTH_BOT") is not None
    assert router.resolve_channel(topic_id=999) is None
    assert router.resolve_channel(topic_id=None) is None

    # Single channel with topic_id=None resolves in direct 1-on-1 chat
    (ch_dir / "channel.yaml").write_text("title: Health\n", encoding="utf-8")
    assert router.resolve_channel(topic_id=None) is not None
    (ch_dir / "channel.yaml").write_text(
        "title: Health\ntopic_id: 55\nbot_token_env: HEALTH_BOT\nexclude_folders:\n  - Finance\n",
        encoding="utf-8",
    )

    assert "Topic ID: `55`" in router.format_id_reply(-100, 777, 55)
    assert "epoch 1" in router.handle_new_session("health")

    photo_ref = router.save_photo_attachment(
        b"jpeg-bytes", caption="Post-run meal", now_dt=datetime(2026, 10, 27, 9, 30, 0)
    )
    assert "![[DataLake/imgs/2026-10-27-093000.jpg]]" in photo_ref
    assert "Post-run meal" in photo_ref
    photo_no_cap = router.save_photo_attachment(b"jpeg-bytes", now_dt=datetime(2026, 10, 27, 9, 30, 1))
    assert photo_no_cap == "![[DataLake/imgs/2026-10-27-093001.jpg]]"

    ch_obj = router.resolve_channel(topic_id=55)
    assert ch_obj is not None
    replies = asyncio.run(router.process_channel_turn(ch_obj, "Hello"))
    assert replies == ["Logged photo!"]

    # Exercise build_telegram_application handlers (/id, /new, text, voice, photo)
    tg_app = router.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11", bot_token_env="HEALTH_BOT")
    handlers = tg_app.handlers[0]
    cmd_id_cb = handlers[0].callback
    cmd_new_cb = handlers[1].callback
    msg_cb = handlers[2].callback

    async def exercise_handlers() -> None:
        replies_sent: list[str] = []

        async def reply_text(text: str) -> None:
            replies_sent.append(text)

        bot_sent: list[str] = []
        bot_message_received = asyncio.Event()

        async def send_message(chat_id: int, message_thread_id: int | None, text: str) -> None:
            bot_sent.append(f"{chat_id}:{message_thread_id}:{text}")
            bot_message_received.set()

        fake_bot = SimpleNamespace(send_message=send_message)
        fake_ctx = SimpleNamespace(bot=fake_bot)

        # /id (with user & without user)
        upd_id = SimpleNamespace(
            effective_message=SimpleNamespace(chat_id=-100, message_thread_id=55, reply_text=reply_text),
            effective_user=SimpleNamespace(id=777),
        )
        await cmd_id_cb(upd_id, fake_ctx)
        await cmd_id_cb(SimpleNamespace(effective_message=None, effective_user=None), fake_ctx)
        assert any("Topic ID: `55`" in r for r in replies_sent)

        # /new (unauthorized, authorized, and unresolved channel)
        await cmd_new_cb(SimpleNamespace(effective_message=None, effective_user=None), fake_ctx)
        await cmd_new_cb(upd_id, fake_ctx)
        assert any("Started fresh context window" in r for r in replies_sent)

        router_unmapped = TelegramRouter(cfg, store, runner, debounce_seconds=0.01)
        tg_unmapped = router_unmapped.build_telegram_application("123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
        upd_unmapped = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100, message_thread_id=999, reply_text=reply_text, voice=None, photo=None, text="hi"
            ),
            effective_user=SimpleNamespace(id=777),
        )
        await tg_unmapped.handlers[0][1].callback(upd_unmapped, fake_ctx)
        await tg_unmapped.handlers[0][2].callback(upd_unmapped, fake_ctx)

        # handle_message: unauthorized, text, photo, voice, and non-matching media
        await msg_cb(SimpleNamespace(effective_message=None, effective_user=None), fake_ctx)
        upd_text = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100, message_thread_id=55, reply_text=reply_text, voice=None, photo=None, text="Ate eggs"
            ),
            effective_user=SimpleNamespace(id=777),
        )
        await msg_cb(upd_text, fake_ctx)

        async def get_photo_file() -> Any:
            async def download_as_bytearray() -> bytearray:
                return bytearray(b"jpg-data")

            return SimpleNamespace(download_as_bytearray=download_as_bytearray)

        upd_photo = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100,
                message_thread_id=55,
                reply_text=reply_text,
                voice=None,
                photo=[SimpleNamespace(get_file=get_photo_file)],
                caption="Salad",
                text=None,
            ),
            effective_user=SimpleNamespace(id=777),
        )
        await msg_cb(upd_photo, fake_ctx)

        async def get_voice_file() -> Any:
            async def download_to_drive(custom_path: Path) -> None:
                custom_path.write_bytes(b"ogg")

            return SimpleNamespace(download_to_drive=download_to_drive)

        upd_voice = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100,
                message_thread_id=55,
                reply_text=reply_text,
                voice=SimpleNamespace(get_file=get_voice_file),
                photo=None,
                text=None,
            ),
            effective_user=SimpleNamespace(id=777),
        )
        with patch("talos.service.transcribe_audio", return_value="Did 20m meditation"):
            await msg_cb(upd_voice, fake_ctx)

        upd_empty = SimpleNamespace(
            effective_message=SimpleNamespace(
                chat_id=-100, message_thread_id=55, reply_text=reply_text, voice=None, photo=None, text=None
            ),
            effective_user=SimpleNamespace(id=777),
        )
        await msg_cb(upd_empty, fake_ctx)
        await asyncio.wait_for(bot_message_received.wait(), timeout=5)
        assert any("Logged photo!" in b for b in bot_sent)

    asyncio.run(exercise_handlers())

    # Test lifespan with TELEGRAM_BOT_TOKEN and channel bot_token_env
    fake_tg_app = MagicMock()

    async def noop_async(*_a: Any, **_kw: Any) -> None:
        return None

    fake_tg_app.initialize = noop_async
    fake_tg_app.start = noop_async
    fake_tg_app.stop = noop_async
    fake_tg_app.shutdown = noop_async
    fake_tg_app.updater = SimpleNamespace(start_polling=noop_async, stop=noop_async)
    with (
        patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok1", "HEALTH_BOT": ""}, clear=False),
        patch.object(TelegramRouter, "build_telegram_application", return_value=fake_tg_app),
    ):
        stop = asyncio.Event()
        stop.set()
        asyncio.run(run_service(cfg, store, runner, stop_event=stop))

    # _await_worker shields running worker tasks across caller cancellation
    async def check_await_worker_cancellation() -> None:
        gate = asyncio.Event()

        async def worker(fail: bool) -> str:
            await gate.wait()
            if fail:
                raise RuntimeError("boom")
            return "ok"

        for fail in (False, True):
            gate.clear()
            w = asyncio.create_task(worker(fail))
            waiter = asyncio.create_task(TelegramRouter._await_worker(w))
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.sleep(0)
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await waiter

        cancelled_task: asyncio.Task[str] = asyncio.create_task(asyncio.sleep(10, result="x"))
        cancelled_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await TelegramRouter._await_worker(cancelled_task)

    asyncio.run(check_await_worker_cancellation())

    # Test is_within_active_hours, run_channel_heartbeat, and heartbeat_loop
    assert is_within_active_hours("invalid") is True
    assert is_within_active_hours("bad-time") is True
    assert is_within_active_hours("09:00-21:30", now_dt=datetime(2026, 10, 27, 14, 0)) is True
    assert is_within_active_hours("09:00-21:30", now_dt=datetime(2026, 10, 27, 3, 0)) is False

    prompts_dir = vcfg.path / ".agents/Prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    (prompts_dir / "operational.yaml").write_text("heartbeat: test heartbeat prompt\n")
    hb_ch = ChannelConfig(
        name="health",
        title="Health",
        topic_id=55,
        heartbeat_interval_hours=4.0,
        heartbeat_active_hours="09:00-21:30",
    )
    assert asyncio.run(router.run_channel_heartbeat(hb_ch, now_dt=datetime(2026, 10, 27, 2, 0))) == []
    with patch.object(runner, "run_heartbeat", side_effect=[None, "Checking in on your hip!"]):
        assert asyncio.run(router.run_channel_heartbeat(hb_ch, now_dt=datetime(2026, 10, 27, 12, 0))) == []
        assert asyncio.run(router.run_channel_heartbeat(hb_ch, now_dt=datetime(2026, 10, 27, 12, 0))) == [
            "Checking in on your hip!"
        ]

    # Exercise heartbeat_loop
    (ch_dir / "channel.yaml").write_text(
        "title: Health\ntopic_id: 55\nheartbeat:\n  interval_hours: 1\n  active_hours: '00:00-23:59'\n",
        encoding="utf-8",
    )
    no_hb_dir = vcfg.path / ".agents" / "channels" / "no_hb"
    no_hb_dir.mkdir(parents=True)
    (no_hb_dir / "channel.yaml").write_text("title: NoHB\n", encoding="utf-8")

    hb_sent: list[str] = []

    async def fake_hb_send(chat_id: int, message_thread_id: int | None, text: str) -> None:
        hb_sent.append(f"{chat_id}:{message_thread_id}:{text}")

    fake_hb_bot = SimpleNamespace(send_message=fake_hb_send)
    sleep_calls = 0

    async def fake_sleep(_sec: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 3:
            raise asyncio.CancelledError()

    clock_ticks = iter([5000.0, 5010.0])
    with (
        patch("talos.service.asyncio.sleep", side_effect=fake_sleep),
        patch.object(router, "run_channel_heartbeat", return_value=["How is your hip?"]),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(router.heartbeat_loop(fake_hb_bot, tick_seconds=0.01, clock=lambda: next(clock_ticks)))
    assert hb_sent == ["-100:55:How is your hip?"]


def test_send_telegram_message_retries_transient_network_errors() -> None:
    from telegram.error import NetworkError, TimedOut

    from talos.service import _send_telegram_message

    calls: list[str] = []

    async def flaky_send(chat_id: int, message_thread_id: int | None, text: str) -> None:
        calls.append(f"{chat_id}:{message_thread_id}:{text}")
        if len(calls) < 3:
            raise TimedOut()

    asyncio.run(
        _send_telegram_message(SimpleNamespace(send_message=flaky_send), -100, 2, "hi", retry_delays=(0.0, 0.0))
    )
    assert len(calls) == 3

    async def always_fail(chat_id: int, message_thread_id: int | None, text: str) -> None:
        raise NetworkError("Bad Gateway")

    with pytest.raises(NetworkError):
        asyncio.run(
            _send_telegram_message(SimpleNamespace(send_message=always_fail), -100, 2, "hi", retry_delays=(0.0,))
        )


def test_cli_commands(tmp_path: Path) -> None:
    runner = CliRunner()
    vault_dir = tmp_path / "vault"
    cfg_path = tmp_path / "config.toml"

    # init (creates config.toml and vault dirs)
    res_init = runner.invoke(app, ["init", "--vault", str(vault_dir), "--config", str(cfg_path)])
    assert res_init.exit_code == 0
    assert cfg_path.exists()
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8").replace(
            'db_path = "talos.db"', f'db_path = "{(tmp_path / "cli.db").as_posix()}"'
        ),
        encoding="utf-8",
    )
    # init again when config.toml already exists
    res_init2 = runner.invoke(app, ["init", "--vault", str(vault_dir), "--config", str(cfg_path)])
    assert res_init2.exit_code == 0

    # channel list when empty
    res_empty_list = runner.invoke(app, ["channel", "list", "--config", str(cfg_path)])
    assert "No channels configured." in res_empty_list.stdout

    # channel add & list
    res_ch_add = runner.invoke(
        app,
        [
            "channel",
            "add",
            "health",
            "--title",
            "Health & Sport",
            "--topic-id",
            "45",
            "--config",
            str(cfg_path),
        ],
    )
    assert res_ch_add.exit_code == 0

    res_ch_list = runner.invoke(app, ["channel", "list", "--config", str(cfg_path)])
    assert "health" in res_ch_list.stdout
    assert "exclude_folders" not in res_ch_list.stdout

    # Add again when SYSTEM.md already exists and without topic_id or exclude_folders
    runner.invoke(app, ["channel", "add", "health", "--config", str(cfg_path)])
    res_ch_list2 = runner.invoke(app, ["channel", "list", "--config", str(cfg_path)])
    assert "exclude_folders" not in res_ch_list2.stdout

    # skill add (twice to cover existing SKILL.md branch)
    res_skill = runner.invoke(
        app, ["skill", "add", "examen", "--description", "Daily review", "--config", str(cfg_path)]
    )
    assert res_skill.exit_code == 0
    runner.invoke(app, ["skill", "add", "examen", "--config", str(cfg_path)])

    # granola commands
    with patch("talos.cli.GranolaClient") as mock_g_cls:
        mock_g_cls.return_value.list_folders.return_value = []
        res_gf_empty = runner.invoke(app, ["granola", "folders"])
        assert "No Granola folders found." in res_gf_empty.stdout

        mock_g_cls.return_value.list_folders.return_value = [{"id": "fol_1", "name": "Meetings"}]
        res_gf = runner.invoke(app, ["granola", "folders"])
        assert "fol_1: Meetings" in res_gf.stdout

        mock_g_cls.return_value.list_notes.return_value = [{"id": "n_sync_1"}, {"id": ""}]
        with patch("talos.granola.process_granola_event", return_value="Granola/note.md"):
            res_sync = runner.invoke(app, ["granola", "sync", "--limit", "5", "--config", str(cfg_path)])
            assert "Synced 1 Granola note(s)" in res_sync.stdout

    # serve command
    with patch("talos.cli.run_service", new_callable=AsyncMock) as mock_run_service:
        res_serve = runner.invoke(app, ["serve", "--config", str(cfg_path)])
        assert res_serve.exit_code == 0
        mock_run_service.assert_called_once()

    # cli() entry point
    with patch("talos.cli.load_dotenv") as mock_dotenv, patch("talos.cli.app") as mock_app:
        cli()
        mock_dotenv.assert_called_once()
        mock_app.assert_called_once()


def test_zotero_client_and_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Markdown to Zotero HTML conversion
    md_sample = (
        "---\ntitle: Test\n---\n# Title\n## Section\n### Sub\n\n- **Bold** item with `code`\nPlain line\n---unclosed"
    )
    html_out = _markdown_to_zotero_html(md_sample)
    assert "<h1>Title</h1>" in html_out
    assert "<h2>Section</h2>" in html_out
    assert "<h3>Sub</h3>" in html_out
    assert "<strong>Bold</strong>" in html_out
    assert "<code>code</code>" in html_out
    assert "<p>• " in html_out
    assert "<p>Plain line</p>" in html_out
    assert _markdown_to_zotero_html("---\nno closing fence") == "<p>---</p>\n<p>no closing fence</p>"

    # Missing API key raises ValueError
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    empty_client = ZoteroClient(group_id="1234567", api_key="")
    with pytest.raises(ValueError, match="ZOTERO_API_KEY"):
        empty_client._headers()

    # Default httpx client context manager
    key_client = ZoteroClient(group_id="1234567", api_key="zkey_123")
    with key_client._client_ctx() as c:
        assert isinstance(c, httpx.Client)

    items_db: list[dict[str, Any]] = [
        {
            "key": "EXIST123",
            "version": 4,
            "data": {
                "itemType": "journalArticle",
                "title": "Attention Is All You Need",
                "creators": [
                    {"firstName": "Ashish", "lastName": "Vaswani"},
                    {"name": "Google Brain"},
                ],
                "date": "2017-06-12",
                "DOI": "10.48550/arXiv.1706.03762",
                "url": "https://arxiv.org/abs/1706.03762/",
                "tags": [{"tag": "transformers"}],
            },
        },
        {
            "key": "NOTE0000",
            "version": 1,
            "data": {"itemType": "note", "note": "<p>skip top note</p>"},
        },
    ]
    children_db: list[dict[str, Any]] = [
        {"key": "PDF00001", "version": 1, "data": {"itemType": "attachment"}},
        {
            "key": "OTHERNTE",
            "version": 1,
            "data": {"itemType": "note", "tags": [{"tag": "other"}]},
        },
    ]

    def zotero_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/groups/1234567/items/top" and request.method == "GET":
            return httpx.Response(200, json=items_db)
        if request.url.path == "/groups/1234567/items" and request.method == "POST":
            payload = json.loads(request.content.decode("utf-8"))[0]
            new_key = "NOTE9999" if payload.get("itemType") == "note" else "NEWITEM1"
            created = {"key": new_key, "version": 1, "data": payload}
            if payload.get("itemType") == "note":
                children_db.append(created)
            else:
                items_db.append(created)
            return httpx.Response(200, json={"successful": {"0": created}})
        if request.url.path.endswith("/children") and request.method == "GET":
            return httpx.Response(200, json=children_db)
        if request.method == "PATCH":
            return httpx.Response(204)
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(zotero_handler))
    zclient = ZoteroClient(group_id="1234567", api_key="zkey_123", http_client=mock_http)

    # Search items
    found = zclient.search_items("Attention")
    assert len(found) == 1
    assert found[0]["key"] == "EXIST123"
    assert found[0]["authors"] == ["Ashish Vaswani", "Google Brain"]

    # Add paper when already exists (by DOI)
    dup = zclient.add_paper(
        title="Attention Is All You Need",
        doi="10.48550/arXiv.1706.03762",
    )
    assert dup["status"] == "exists"
    assert dup["key"] == "EXIST123"

    # Add new paper when search returns a non-exact candidate
    created = zclient.add_paper(
        title="Attention in Subliminal Learning",
        authors=["Alex Cloud", "OpenAI", "   "],
        date_str="2026-04-15",
        url="https://arxiv.org/abs/2604.00001",
        doi="",
        abstract=" Behavioral traits transfer.",
        tags=["ai-safety", ""],
    )
    assert created["status"] == "created"
    assert created["key"] == "NEWITEM1"
    assert created["zotero_uri"] == "zotero://select/groups/1234567/items/NEWITEM1"

    # Save child note: first call creates, second call updates existing minerva-summary note
    note_res1 = zclient.save_note("NEWITEM1", "## Summary\n- Key finding", tags=["llm"])
    assert note_res1 == {"status": "created", "item_key": "NEWITEM1", "note_key": "NOTE9999"}

    note_res2 = zclient.save_note("NEWITEM1", "## Updated Summary\n- New finding", tags=["llm"])
    assert note_res2 == {"status": "updated", "item_key": "NEWITEM1", "note_key": "NOTE9999"}

    # Channel loading & CLI display with zotero_group_id + execute_tool + AgentRunner with Zotero tools
    vcfg = _make_vault(tmp_path)
    papers_dir = vcfg.path / vcfg.channels_dir / "papers"
    papers_dir.mkdir(parents=True, exist_ok=True)
    (papers_dir / "channel.yaml").write_text(
        "title: Papers\ntopic_id: 28\nzotero_group_id: '1234567'\n",
        encoding="utf-8",
    )
    channels = load_channels(vcfg)
    assert channels["papers"].zotero_group_id == "1234567"

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[vault]\npath = "{vcfg.path.as_posix()}"\nchannels_dir = "{vcfg.channels_dir}"\n',
        encoding="utf-8",
    )
    cli_res = CliRunner().invoke(app, ["channel", "list", "--config", str(cfg_path)])
    assert "zotero_group_id=1234567" in cli_res.stdout

    store = ConversationStore(tmp_path / "talos.db")
    no_zotero_sb = VaultSandbox(vcfg, ChannelConfig(name="general", title="General"))
    assert "not enabled" in execute_tool(no_zotero_sb, store, "zotero_search", {"query": "test"})

    papers_sb = VaultSandbox(vcfg, channels["papers"])
    prompt = build_system_prompt(papers_sb)
    assert prompt == ""
    assert "Zotero Group Library ID: 1234567" in build_runtime_context(papers_sb)

    assert "EXIST123" in execute_tool(papers_sb, store, "zotero_search", {"query": "Attention"}, zotero_client=zclient)
    assert "EXIST123" in execute_tool(
        papers_sb,
        store,
        "zotero_add_paper",
        {"title": "Attention Is All You Need", "authors": ["Ashish Vaswani"], "tags": ["ml"]},
        zotero_client=zclient,
    )
    assert "NOTE9999" in execute_tool(
        papers_sb,
        store,
        "zotero_save_note",
        {"item_key": "NEWITEM1", "note_markdown": "# Note", "tags": ["review"]},
        zotero_client=zclient,
    )
