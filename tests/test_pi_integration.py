import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from talos.agent import AgentRunner, ConversationStore
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.vault import VaultSandbox


def test_timeout_evidence_is_bounded_and_omits_arguments():
    from talos.backends.pi import _timeout_evidence

    events = [{"type": "message_end", "message": {"stopReason": "length"}}]
    for i in range(8):
        events.append(
            {
                "type": "tool_execution_start",
                "toolCallId": str(i),
                "toolName": "edit_file",
                "args": {"secret": "private"},
            }
        )
    events.append({"type": "tool_execution_end", "toolCallId": "0", "toolName": "edit_file", "isError": False})
    events.append({"type": "tool_execution_end", "toolCallId": "1", "toolName": "edit_file", "isError": True})
    text, counts = _timeout_evidence(events)
    assert "edit_file #1: completed" in text and "edit_file #2: failed" in text
    assert "unresolved" in text and "2 additional" in text and "private" not in text
    assert counts == {"tool_calls": 8, "output_limit_events": 1}
    text, counts = _timeout_evidence(
        [
            {"type": "message_end", "message": {}},
            {"type": "tool_execution_start", "toolCallId": "invalid space", "toolName": "edit_file"},
            {"type": "tool_execution_start", "toolCallId": "valid", "toolName": "unsafe name"},
        ]
    )
    assert text == "tool #1: unresolved"
    assert counts == {"tool_calls": 1, "output_limit_events": 0}
    text, _ = _timeout_evidence([{"type": "tool_execution_end", "toolCallId": "x", "toolName": "edit_file"}])
    assert text == "edit_file #1: unresolved"
    text, _ = _timeout_evidence([{"type": "tool_execution_start", "toolCallId": "y"}])
    assert text == "tool #1: unresolved"


def test_local_pi_uses_talos_broker_and_returns_final_text(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test", max_tool_steps=3))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="local-model"),
        ConversationStore(tmp_path / "history.db"),
    )
    events = [
        {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
        },
        {"type": "agent_end"},
    ]
    with patch(
        "talos.backends.pi_local.run_pi",
        return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), ""),
    ) as run:
        assert runner.run_turn(sandbox, "Hello") == "Done."
    assert run.call_args.kwargs["model"] == "local-model"
    assert run.call_args.kwargs["base_url"] == "http://127.0.0.1:8000/v1"
    assert run.call_args.kwargs["max_steps"] == 3
    assert "read_file" in {tool["name"] for tool in run.call_args.args[2]}


def test_local_pi_reports_model_error_instead_of_empty_success(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="local-model"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "failed"}}
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        assert "failed" in runner.run_turn(sandbox, "Hello").lower()


@pytest.mark.parametrize(
    ("stop_reason", "error", "expected"),
    [
        ("length", "", "output limit"),
        ("error", "maximum context length exceeded", "context limit"),
        ("error", "request timed out with private details", "timed out"),
        ("error", "too many images in prompt", "image limit"),
        (
            "error",
            '400: {"code":400,"message":"Failed to load image or audio file"}',
            "could not load the attached image",
        ),
    ],
)
def test_pi_reports_sanitized_model_failure_reason(tmp_path: Path, stop_reason: str, error: str, expected: str) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {"type": "message_end", "message": {"role": "assistant", "stopReason": stop_reason, "errorMessage": error}}
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        result = runner.run_turn(sandbox, "Hello")
    assert expected in result.lower() and "private details" not in result


def test_pi_process_is_configured_for_brokered_tools_only(tmp_path: Path, monkeypatch) -> None:
    from talos.backends.pi_local import run_pi

    monkeypatch.setenv("PRIVATE_TEST_CREDENTIAL", "must-not-be-forwarded")
    broker = MagicMock()

    def capture(command, **kwargs):
        env = kwargs["env"]
        agent_dir = Path(env["PI_CODING_AGENT_DIR"])
        models = json.loads((agent_dir / "models.json").read_text())
        tools = json.loads((agent_dir / "tools.json").read_text())
        ext_path = Path(command[command.index("--extension") + 1])
        assert models["providers"]["talos-local"]["baseUrl"] == "http://localhost:8000/v1"
        assert models["providers"]["talos-local"]["models"][0]["maxTokens"] == 16384
        assert models["providers"]["talos-local"]["models"][0]["contextWindow"] == 64000
        assert tools == []
        assert ext_path == agent_dir / "talos-tools.mjs" and "pi.registerTool" in ext_path.read_text()
        assert (
            "--no-builtin-tools" in command
            and "--no-extensions" in command
            and "--no-mcp" in command
            and "--no-approve" in command
            and "--no-session" in command
        )
        assert "PRIVATE_TEST_CREDENTIAL" not in env
        assert kwargs["input"] == b"private prompt"
        assert "private prompt" not in command
        system_path = Path(command[command.index("--system-prompt") + 1])
        assert system_path.read_text() == "channel instructions"
        return subprocess.CompletedProcess(command, 0, "", "")

    with (
        patch("talos.backends.pi_local.ToolBroker", broker),
        patch("talos.backends.pi_local.subprocess.run", side_effect=capture),
    ):
        run_pi(
            tmp_path,
            "private prompt",
            [],
            lambda *_: "ok",
            max_steps=2,
            base_url="http://localhost:8000/v1",
            model="local",
            system_prompt="channel instructions",
            max_output_tokens=16384,
            context_window=64000,
        )
    assert broker.call_args.kwargs["max_steps"] == 2

    def capture_reasoning(command, **kwargs):
        agent_dir = Path(kwargs["env"]["PI_CODING_AGENT_DIR"])
        models = json.loads((agent_dir / "models.json").read_text())
        provider = models["providers"]["talos-local"]
        assert provider["compat"]["supportsReasoningEffort"] is True
        assert provider["models"][0]["reasoning"] is True
        assert command[command.index("--thinking") + 1] in ("medium", "off")
        return subprocess.CompletedProcess(command, 0, "", "")

    with (
        patch("talos.backends.pi_local.ToolBroker", broker),
        patch("talos.backends.pi_local.subprocess.run", side_effect=capture_reasoning) as run_mock,
    ):
        run_pi(
            tmp_path,
            "p",
            [],
            lambda *_: "ok",
            max_steps=1,
            base_url="http://localhost:8000/v1",
            model="local",
            system_prompt="sys",
            reasoning="medium",
        )
        assert "--thinking" in run_mock.call_args.args[0] and "medium" in run_mock.call_args.args[0]
        run_pi(
            tmp_path,
            "p",
            [],
            lambda *_: "ok",
            max_steps=1,
            base_url="http://localhost:8000/v1",
            model="local",
            system_prompt="sys",
            reasoning="none",
        )
        assert "off" in run_mock.call_args.args[0]


def test_pi_papers_use_larger_output_budget(tmp_path: Path) -> None:
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }
    for group, expected in [("123", 16384), (None, 8192)]:
        sandbox = VaultSandbox(
            VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test", zotero_group_id=group)
        )
        with patch(
            "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
        ) as run:
            runner.run_turn(sandbox, "Hello")
        assert run.call_args.kwargs["max_output_tokens"] == expected


def test_pi_channel_model_limit_overrides(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(
            name="papers",
            title="Papers",
            zotero_group_id="1",
            pi_context_window=64000,
            pi_max_output_tokens=12000,
            pi_timeout_seconds=1200,
        ),
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ) as run:
        runner.run_turn(sandbox, "Hello")
    assert run.call_args.kwargs["context_window"] == 64000
    assert run.call_args.kwargs["max_output_tokens"] == 12000
    assert run.call_args.kwargs["timeout_seconds"] == 1200


def test_pi_preserves_partial_text_when_output_limit_is_hit(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "length",
            "content": [{"type": "text", "text": "Partial review."}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        result = runner.run_turn(sandbox, "Review")
    assert "output limit" in result.lower() and "partial review" in result.lower() and "incomplete" in result.lower()


def test_pi_photo_must_be_passed_to_model(tmp_path: Path) -> None:
    path = tmp_path / "DataLake/imgs/photo.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xd8\xffsynthetic")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Red."}]},
    }
    result = subprocess.CompletedProcess([], 0, json.dumps(event), "")
    with patch("talos.backends.pi_local.run_pi", return_value=result):
        assert "could not be inspected" in runner.run_turn(sandbox, "Describe", attachments=["DataLake/imgs/photo.jpg"])

    def inspect(_root, _prompt, tools, execute, **_kwargs):
        assert "view_photo" in {tool["name"] for tool in tools}
        assert execute("view_photo", {"rel_path": "other.jpg"})[1]
        content, failed = execute("view_photo", {"rel_path": "DataLake/imgs/photo.jpg"})
        assert not failed and content[0]["type"] == "image"
        text, failed = execute("read_file", {"rel_path": "missing.txt"})
        assert not failed and "file not found" in text.lower()
        err_text, err_failed = execute("read_file", {"rel_path": "../escape.txt"})
        assert err_failed and "error" in err_text.lower()
        return result

    with patch("talos.backends.pi_local.run_pi", side_effect=inspect):
        assert runner.run_turn(sandbox, "Describe", attachments=["DataLake/imgs/photo.jpg"]) == "Red."


def test_pi_reports_failed_tools_and_provisional_pdf_review(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    events = [
        {"type": "tool_execution_end", "isError": True},
        {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Review."}]},
        },
    ]
    with patch(
        "talos.backends.pi_local.run_pi",
        return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), ""),
    ):
        result = runner.run_turn(sandbox, "Review paper.pdf")
    assert "provisional" in result.lower()
    assert "tool failed" in result.lower()


@pytest.mark.parametrize("max_steps", [1, 2])
def test_pi_reports_zotero_save_outcome_after_vault_edit(tmp_path: Path, max_steps: int) -> None:
    from talos.backends.mcp_broker import ToolBroker

    channel = ChannelConfig(name="papers", title="Papers", zotero_group_id="123", max_tool_steps=max_steps)
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), channel)
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    note = tmp_path / "review.md"
    note.write_text("Draft")
    model_reply = "The review was saved and synced to Zotero."

    def run(_root, _prompt, tools, execute, *, max_steps, on_reject, **_kwargs):
        broker = ToolBroker(tmp_path / "broker.sock", tools, execute, max_steps=max_steps, on_reject=on_reject)
        edit = {"rel_path": "review.md", "old_text": "Draft", "new_text": "Review"}
        save = {"item_key": "PAPER", "note_markdown": "Review"}
        assert not broker.dispatch({"op": "call", "name": "edit_file", "arguments": edit})["isError"]
        result = broker.dispatch({"op": "call", "name": "zotero_save_note", "arguments": save})
        events = [
            {"type": "tool_execution_end", "toolName": "zotero_save_note", "isError": result["isError"]},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": model_reply}],
                },
            },
        ]
        return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")

    with (
        patch("talos.backends.pi_local.run_pi", side_effect=run),
        patch("talos.tool_executor.ZoteroClient") as zotero,
    ):
        zotero.return_value.save_note.return_value = {"status": "updated", "note_key": "NOTE"}
        reply = runner.run_turn(sandbox, "Update the review and sync the note.")
    assert note.read_text() == "Review"
    trace = store.list_traces(channel="papers")[0]
    if max_steps == 1:
        zotero.assert_not_called()
        assert "Zotero note save did not run" in reply and "step limit" in reply
        assert model_reply not in reply and trace["status"] == "error"
    else:
        zotero.return_value.save_note.assert_called_once()
        assert reply == model_reply and trace["status"] == "completed"


@pytest.mark.parametrize(
    ("failure", "category"),
    [(PermissionError("HTTP 403"), "access_denied"), (ValueError("HTTP 429"), "rate_limited")],
)
def test_pi_paper_blocked_source_saves_metadata_without_llm_and_resumes_on_pdf(
    tmp_path: Path, failure: Exception, category: str
) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        store,
    )
    with (
        patch(
            "talos.papers.pipeline._resolve_metadata",
            return_value={"title": "Paywalled Paper", "authors": ["Ada Lovelace"]},
        ),
        patch("talos.papers.pipeline.acquire_pdf", side_effect=failure),
        patch("talos.backends.pi_local.run_pi") as run_pi,
    ):
        blocked = runner.run_turn(sandbox, "Review https://doi.org/10.1234/paywalled")
    assert run_pi.call_count == 0
    assert "Paywalled Paper" in blocked
    assert category in blocked
    assert "attach the PDF" in blocked

    pdf_path = tmp_path / "DataLake" / "Papers" / "abc123.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%fake")
    event = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "## Summary\nGood."}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ) as run_pi:
        resumed = runner.run_turn(sandbox, "[PDF attached: DataLake/Papers/abc123.pdf]")
    assert run_pi.call_count == 1
    tool_names = {tool["name"] for tool in run_pi.call_args.args[2]}
    assert "paper_text" in tool_names
    assert "download_paper_pdf" not in tool_names
    assert "read_paper_pdf" not in tool_names
    assert "zotero_save_note" not in tool_names
    assert "Saved vault note" in resumed
    assert list((tmp_path / "Papers").glob("paywalled-paper-*.md"))


def test_pi_frontier_paper_analysis_publishes_then_runs_vault_turn(tmp_path: Path) -> None:
    import sqlite3

    (tmp_path / "Papers" / "Others").mkdir(parents=True)
    pdf_path = tmp_path / "DataLake" / "Papers" / "frontier.pdf"
    pdf_path.parent.mkdir(parents=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%frontier")

    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(
            name="papers",
            title="Papers",
            zotero_group_id="1234567",
            paper_analysis_model="gpt-4o",
            paper_analysis_prompt="Analyze paper.",
        ),
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )

    # Frontier failure returns clean message without invoking Pi
    with (
        patch("talos.papers.pipeline.analyze_paper", return_value=(None, "Paper analysis failed (RuntimeError).")),
        patch("talos.backends.pi_local.run_pi") as run_pi_err,
    ):
        err_reply = runner.run_turn(sandbox, "[PDF attached: DataLake/Papers/frontier.pdf]")
    assert "Paper analysis failed" in err_reply and run_pi_err.call_count == 0

    events = [
        {"type": "tool_execution_end", "isError": True},
        {"type": "tool_execution_end", "isError": False},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "Synced & analyzed. TL;DR + [[Connections]]."}],
            },
        },
    ]
    with (
        patch(
            "talos.papers.pipeline.analyze_paper",
            return_value=("Tags: science\n\n# Academic Reading Notes\n## Connections\nPending.", None),
        ),
        patch(
            "talos.backends.pi_local.run_pi",
            return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), ""),
        ) as run_pi,
    ):
        reply = runner.run_turn(sandbox, "[PDF attached: DataLake/Papers/frontier.pdf]")

    assert run_pi.call_count == 1
    prompt_arg = run_pi.call_args.args[1]
    tool_names = {tool["name"] for tool in run_pi.call_args.args[2]}
    assert "Active Paper (Frontier Analysis Complete)" in prompt_arg
    assert "single concise Telegram message" in prompt_arg
    assert "confirm only if synced" in prompt_arg
    assert "TL;DR from the frontier model analysis" in prompt_arg
    assert "related papers and notes from the vault" in prompt_arg
    assert "edit_file" in tool_names and "zotero_save_note" in tool_names
    assert "paper_text" not in tool_names and "zotero_add_paper" not in tool_names
    assert reply == "Synced & analyzed. TL;DR + [[Connections]]."
    assert "Provisional:" not in reply and "tool failed" not in reply.lower()

    # Follow-up turn referencing the same paper reuses existing vault note without overwriting it, and tolerates DB error in log_model_call
    with (
        patch("talos.papers.pipeline.analyze_paper", return_value=("New analysis", None)),
        patch(
            "talos.backends.pi_local.run_pi",
            return_value=subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), ""),
        ) as run_pi2,
        patch.object(runner.store, "log_model_call", side_effect=sqlite3.OperationalError("locked")),
    ):
        followup = runner.run_turn(sandbox, "On DataLake/Papers/frontier.pdf, here is my reflection.")
    assert "Already published" in run_pi2.call_args.args[1]
    assert followup == "Synced & analyzed. TL;DR + [[Connections]]."


def test_pi_ordinary_chat_in_paper_channel_has_no_provisional_warning(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Hi there."}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        reply = runner.run_turn(sandbox, "Hello, what did we read?")
    assert reply == "Hi there."


def test_pdfvision_page_tool_is_only_exposed_to_papers(tmp_path: Path) -> None:
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }
    result = subprocess.CompletedProcess([], 0, json.dumps(event), "")
    for group, expected in [("123", True), (None, False)]:
        sandbox = VaultSandbox(
            VaultConfig(path=tmp_path), ChannelConfig(name="channel", title="Channel", zotero_group_id=group)
        )
        with patch("talos.backends.pi_local.run_pi", return_value=result) as run:
            runner.run_turn(sandbox, "Hello")
        assert ("view_paper_page" in {tool["name"] for tool in run.call_args.args[2]}) is expected


def test_pi_routes_pdf_page_images_through_broker(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "A chart."}]},
    }

    def run(_root, _prompt, _tools, execute, **_kwargs):
        content, failed = execute("view_paper_page", {"rel_path": "paper.pdf", "page": 1})
        assert not failed and content[1]["type"] == "image"
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with (
        patch(
            "talos.papers.session.inspect_page",
            return_value=(
                [
                    {
                        "type": "text",
                        "text": "PDF data\n"
                        + json.dumps({"path": "paper.pdf", "sha256": "hash", "total_pages": 2, "page": {"page": 1}}),
                    },
                    {"type": "image", "mimeType": "image/png", "data": "eA=="},
                ],
                False,
            ),
        ),
        patch("talos.backends.pi_local.run_pi", side_effect=run),
    ):
        response = runner.run_turn(sandbox, "Read the paper")
        assert "A chart" in response and "1/2 pages supplied" in response


def test_pi_pdf_coverage_rejects_bad_metadata_and_counts_distinct_pages(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }

    def page(number):
        return [
            {
                "type": "text",
                "text": "data\n"
                + json.dumps({"path": "paper.pdf", "sha256": "hash", "total_pages": 2, "page": {"page": number}}),
            },
            {"type": "image", "data": "eA==", "mimeType": "image/png"},
        ]

    results = iter(
        [
            (page(1), False),
            (page(1), False),
            (page(2), False),
            ("failed", True),
            ([{"type": "text", "text": "data\n{}"}], False),
            (
                [
                    {
                        "type": "text",
                        "text": "data\n"
                        + json.dumps({"path": "paper.pdf", "sha256": "hash", "total_pages": 2, "page": {"page": 9}}),
                    }
                ],
                False,
            ),
        ]
    )

    def run(_root, _prompt, _tools, execute, **_kwargs):
        for expected in (False, False, False, True, True, True):
            assert execute("view_paper_page", {"rel_path": "paper.pdf", "page": 1})[1] is expected
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with (
        patch("talos.papers.session.inspect_page", side_effect=lambda *_: next(results)),
        patch("talos.backends.pi_local.run_pi", side_effect=run),
    ):
        assert "2/2 pages supplied" in runner.run_turn(sandbox, "Review")


def test_pi_paper_checkpoint_resumes_across_turns(tmp_path: Path) -> None:
    import hashlib

    from talos.papers.progress import PaperProgress

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-example")
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }
    content = [
        {
            "type": "text",
            "text": "data\n"
            + json.dumps({"path": "paper.pdf", "sha256": digest, "total_pages": 2, "page": {"page": 1}}),
        },
        {"type": "image", "data": "eA==", "mimeType": "image/png"},
    ]

    def first(_root, _prompt, _tools, execute, **_kwargs):
        assert not execute("view_paper_page", {"rel_path": "paper.pdf", "page": 1})[1]
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with (
        patch("talos.papers.session.inspect_page", return_value=(content, False)),
        patch("talos.backends.pi_local.run_pi", side_effect=first),
    ):
        runner.run_turn(sandbox, "Start")
    assert PaperProgress(tmp_path / "history.db").get("papers:0", "paper.pdf", digest)["pages_supplied"] == [1]

    runner.store.increment_epoch("papers")
    assert PaperProgress(tmp_path / "history.db").get("papers:1", "paper.pdf", digest)["pages_supplied"] == []


def test_pi_paper_tools_record_model_call_and_successful_actions(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-example")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        store,
    )
    monkeypatch.setattr("talos.papers.text.extract_pdf_pages", lambda _: ["paper text"])
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }

    def run(_root, _prompt, _tools, execute, **_kwargs):
        assert not execute("paper_text", {"rel_path": "paper.pdf"})[1]
        assert execute("paper_text", {"rel_path": "missing.pdf"})[1]
        assert not execute("write_file", {"rel_path": "note.md", "content": "review"})[1]
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=run):
        runner.run_turn(sandbox, "Review")
    trace = store.get_trace(store.list_traces(channel="papers")[0]["trace_id"])
    assert trace is not None
    req = trace["model_calls"][0]["request"]
    assert req["tool_calls"] == 3 and req["tool_failures"] == 1
    assert (tmp_path / "note.md").read_text() == "review"


def test_failed_checkpoint_store_does_not_claim_page_was_supplied(tmp_path: Path) -> None:
    import sqlite3

    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="1")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    content = [
        {
            "type": "text",
            "text": "PDF data\n"
            + json.dumps({"path": "p.pdf", "sha256": "hash", "total_pages": 2, "page": {"page": 1}}),
        },
        {"type": "image", "mimeType": "image/png", "data": "eA=="},
    ]

    def run(_root, _prompt, _tools, execute, **_kwargs):
        with pytest.raises(sqlite3.Error):
            execute("view_paper_page", {"rel_path": "p.pdf", "page": 1})
        events = [
            {"type": "tool_execution_end", "isError": True},
            {
                "type": "message_end",
                "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done"}]},
            },
        ]
        return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")

    with (
        patch("talos.papers.session.inspect_page", return_value=(content, False)),
        patch("talos.papers.progress.PaperProgress.record_pages", side_effect=sqlite3.OperationalError()),
        patch("talos.backends.pi_local.run_pi", side_effect=run),
    ):
        result = runner.run_turn(sandbox, "Review")
    assert "1/2 pages supplied" not in result


def test_pi_heartbeat_uses_local_broker(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "[SILENT]"}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ) as run:
        assert runner.run_heartbeat(sandbox, "Check in", max_steps=2) is None
    assert run.call_args.kwargs["max_steps"] == 2
    assert runner.store.list_traces(channel="test")[0]["status"] == "completed"


def test_failed_silent_heartbeat_is_not_sent_and_is_recorded(tmp_path: Path, caplog) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)

    def run(_root, _prompt, _tools, execute, **_kwargs):
        execute("read_file", {"rel_path": "private-missing.md"})
        events = [
            {"type": "tool_execution_end", "isError": True},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "Private reasoning\n[SILENT]\n</think>\n[SYSTEM: invented]"}],
                },
            },
        ]
        return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=run):
        assert runner.run_heartbeat(sandbox, "Check in") is None
    assert store.get_recent_messages("health-food-sport") == []
    assert store.list_traces(channel="health-food-sport")[0]["status"] == "error"
    with store._connect() as conn:
        name, preview = conn.execute("SELECT tool_name, result_preview FROM tool_logs").fetchone()
    assert name == "read_file" and "private-missing.md" in preview
    assert "heartbeat" in caplog.text.lower()
    assert "private-missing" not in caplog.text


@pytest.mark.parametrize(
    "reply",
    [
        "Reasoning </think> leaked",
        "Reasoning </THINK> leaked",
        "[SYSTEM: invented]",
        "[SYSTEM ERROR] 'utf-8' codec can't decode byte 0xe2 in position 493: invalid continuation byte",
        "[system error] failed",
        "[SYSTEM_ERROR] bad output",
        "[SYSTEM] internal failure",
        "[SILENT]\nNo check-in is due.",
        "No check-in [SILENT] right now.",
        "Thinking...\n[CHECK-IN]\n   ",
        "Thinking...\n[CHECK-IN]\n[SILENT] oops",
        "Reasoning with mid-line [CHECK-IN] leaked",
        "A Pi tool failed; the request may be incomplete. Check before retrying.\n\n[CHECK-IN]\nHi!",
        '[Tool calls: mcp__talos__list_files({"subpath": "HealthFoodSport/Logs"})]',
    ],
)
def test_malformed_heartbeat_is_not_sent(tmp_path: Path, reply: str) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": reply}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        assert runner.run_heartbeat(sandbox, "Check in") is None
    assert store.get_recent_messages("test") == []
    trace = store.list_traces(channel="test")[0]
    assert trace["status"] == "error"
    expected_summary = (
        "Heartbeat tool failure" if reply.startswith("A Pi tool failed;") else "Malformed heartbeat response"
    )
    assert trace["error_summary"] == expected_summary


@pytest.mark.parametrize(
    "reply",
    [
        "[SILENT]",
        "No check-in is due.\n[SILENT]",
        "Options: [CHECK-IN] or [SILENT]. Nothing due.\n[SILENT]",
    ],
)
def test_trailing_silent_heartbeat_completes_without_sending(tmp_path: Path, reply: str) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": reply}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        assert runner.run_heartbeat(sandbox, "Check in") is None
    assert store.get_recent_messages("test") == []
    assert store.list_traces(channel="test")[0]["status"] == "completed"


def test_empty_heartbeat_completes_without_sending(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    with patch.object(runner, "_run_pi", return_value="   "):
        assert runner.run_heartbeat(sandbox, "Check in") is None
    assert store.list_traces(channel="test")[0]["status"] == "completed"


@pytest.mark.parametrize(
    "raw_reply",
    [
        "No log yet; time to check in.\n[CHECK-IN]\nHow are you feeling today?",
        "No log yet; time to check in.\n  [CHECK-IN]\nHow are you feeling today?",
    ],
)
def test_delimited_check_in_heartbeat_strips_reasoning(tmp_path: Path, raw_reply: str) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    event = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": raw_reply}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        reply = runner.run_heartbeat(sandbox, "Check in")
    assert reply == "How are you feeling today?"
    assert [m["content"] for m in store.get_recent_messages("test")] == ["How are you feeling today?"]
    assert store.list_traces(channel="test")[0]["status"] == "completed"


def test_pi_benign_read_file_miss_completes_without_warning(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)

    def _run(_root, _prompt, _tools, execute, **_kwargs):
        text, failed = execute("read_file", {"rel_path": "Logs/2026-12-10.md"})
        events = [
            {"type": "tool_execution_end", "toolName": "mcp__talos__read_file", "result": text, "isError": failed},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": "No log yet."}],
                },
            },
        ]
        return subprocess.CompletedProcess([], 0, "\n".join(json.dumps(e) for e in events), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_run):
        reply = runner.run_turn(sandbox, "Check today")
    assert reply == "No log yet."
    assert store.list_traces(channel="test")[0]["status"] == "completed"


def test_tool_call_text_in_direct_reply_is_reported(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    event = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "[Tool calls: mcp__talos__list_files({})]"}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        reply = runner.run_turn(sandbox, "Hello")
    assert "could not be completed" in reply
    assert store.list_traces(channel="test")[0]["status"] == "error"


def test_heartbeat_allows_normal_system_wording(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    store = ConversationStore(tmp_path / "history.db")
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://localhost/v1", model="local"), store)
    reply = "Checking on [systemic] fatigue today?"
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": reply}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        assert runner.run_heartbeat(sandbox, "Check in") == reply
    assert [m["content"] for m in store.get_recent_messages("test")] == [reply]
    assert store.list_traces(channel="test")[0]["status"] == "completed"


def test_pi_paper_review_gets_longer_timeout(tmp_path: Path) -> None:
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done."}]},
    }
    result = subprocess.CompletedProcess([], 0, json.dumps(event), "")
    for group, timeout in [("123", 900), (None, 330)]:
        sandbox = VaultSandbox(
            VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test", zotero_group_id=group)
        )
        with patch("talos.backends.pi_local.run_pi", return_value=result) as run:
            runner.run_turn(sandbox, "Hello")
        assert run.call_args.kwargs["timeout_seconds"] == timeout


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (FileNotFoundError(), "not installed"),
        (subprocess.TimeoutExpired(cmd="pi", timeout=330), "timed out"),
        (ValueError("invalid configuration"), "configuration"),
        (subprocess.CompletedProcess([], 1, "sensitive output", "sensitive error"), "failed"),
        (subprocess.CompletedProcess([], 0, "invalid json", ""), "invalid"),
        (subprocess.CompletedProcess([], 0, "", ""), "failed"),
        (
            subprocess.CompletedProcess(
                [],
                0,
                json.dumps(
                    {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": []}}
                ),
                "",
            ),
            "empty",
        ),
    ],
)
def test_pi_failures_are_reported_without_process_output(tmp_path: Path, outcome, expected: str) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    with patch("talos.backends.pi_local.run_pi") as run:
        if isinstance(outcome, Exception):
            run.side_effect = outcome
        else:
            run.return_value = outcome
        response = runner.run_turn(sandbox, "Hello")
        run.assert_called_once()
    assert expected in response.lower()
    assert "sensitive" not in response


def test_pi_rejects_missing_model_or_endpoint(tmp_path: Path) -> None:
    from talos.backends.pi_local import run_pi

    with pytest.raises(ValueError, match="model and"):
        run_pi(tmp_path, "hello", [], lambda *_: "ok", max_steps=1, base_url="", model="local", system_prompt="system")


def test_pi_papers_channel_never_claims_verified_review(tmp_path: Path) -> None:
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers", zotero_group_id="123")
    )
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "Here is the summary."}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ):
        assert runner.run_turn(sandbox, "Summarize article.pdf").startswith("Provisional:")


def test_pi_channel_override_uses_its_model_without_changing_global_configuration(tmp_path: Path) -> None:
    config = AgentConfig(backend="openai", base_url="http://localhost:8000/v1", model="global-model")
    runner = AgentRunner(config, ConversationStore(tmp_path / "history.db"))
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="trial", title="Trial", agent_backend="pi", agent_model="trial-model"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Hello."}]},
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(event), "")
    ) as run:
        assert runner.run_turn(sandbox, "Hello") == "Hello."
    assert run.call_args.kwargs["model"] == "trial-model"
    assert config.backend == "openai" and config.model == "global-model"


def test_pi_missing_or_excess_photos_fail_closed(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    assert "resend" in runner.run_turn(sandbox, "Describe", attachments=["DataLake/imgs/missing.jpg"])
    folder = tmp_path / "DataLake/imgs"
    folder.mkdir(parents=True)
    paths = []
    for index in range(5):
        path = folder / f"{index}.jpg"
        path.write_bytes(b"\xff\xd8\xffsynthetic")
        paths.append(f"DataLake/imgs/{index}.jpg")
    assert "resend" in runner.run_turn(sandbox, "Describe all", attachments=paths)


def test_pi_rejects_photo_changed_after_prompt_is_prepared(tmp_path: Path) -> None:
    path = tmp_path / "DataLake/imgs/photo.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xd8\xfforiginal")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Red."}]},
    }

    def inspect(_root, _prompt, _tools, execute, **_kwargs):
        path.write_bytes(b"\xff\xd8\xffchanged")
        assert execute("view_photo", {"rel_path": "DataLake/imgs/photo.jpg"})[1]
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=inspect):
        assert "could not be inspected" in runner.run_turn(sandbox, "Describe", attachments=["DataLake/imgs/photo.jpg"])


def test_pi_marks_stale_historical_images_unavailable_and_preserves_tool_descriptions(tmp_path: Path) -> None:
    path = tmp_path / "DataLake/imgs/photo.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xd8\xffdifferent")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Unavailable."}]},
    }
    tool = {"function": {"name": "example", "description": "An example.", "parameters": {"type": "object"}}}

    def capture(_root, prompt, tools, _execute, **_kwargs):
        assert "[Photo unavailable.]" in prompt
        assert tools[0]["description"] == "An example."
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with (
        patch.object(runner, "_active_tools", return_value=[tool]),
        patch("talos.backends.pi_local.run_pi", side_effect=capture),
    ):
        assert (
            runner._run_pi(
                sandbox,
                "system",
                [{"role": "user", "content": "Photo"}],
                [[("DataLake/imgs/photo.jpg", "old-digest"), ("DataLake/imgs/missing.jpg", "old-digest")]],
                "Describe",
                [],
                None,
            )
            == "Unavailable."
        )


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("heartbeat", [False, True])
def test_pi_without_endpoint_never_runs_a_cli(tmp_path: Path, override: bool, heartbeat: bool) -> None:
    channel = ChannelConfig(name="test", title="Test", agent_backend="pi" if override else None)
    config = AgentConfig(backend="openai" if override else "pi", model="local")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), channel)
    runner = AgentRunner(config, ConversationStore(tmp_path / "history.db"))
    with patch("talos.backends.pi_local.run_pi") as local:
        reply = runner.run_heartbeat(sandbox, "hello") if heartbeat else runner.run_turn(sandbox, "hello")
    assert reply is not None and "configuration" in reply.lower() and "endpoint" in reply.lower()
    local.assert_not_called()


def test_pi_photo_failure_warns_after_a_tool_action(tmp_path: Path) -> None:
    photo = tmp_path / "DataLake/imgs/photo.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"\xff\xd8\xffsynthetic")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="test", title="Test"))
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "history.db"),
    )
    event = {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done"}]},
    }

    def write_without_inspecting(_root, _prompt, _tools, execute, **_kwargs):
        _, failed = execute("write_file", {"rel_path": "note.md", "content": "completed"})
        assert not failed
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=write_without_inspecting):
        reply = runner.run_turn(sandbox, "Write and inspect", attachments=["DataLake/imgs/photo.jpg"])
    assert (tmp_path / "note.md").read_text() == "completed"
    assert "could not be inspected" in reply.lower()
    assert "actions may have completed" in reply.lower()
    assert "check before retrying" in reply.lower()

    # Current photo unreadable/missing or changed digest returns None / photo-unavailable without running Pi
    from talos.photo_tools import prepare_broker_photos

    assert (
        prepare_broker_photos(
            sandbox, [], [[]], "Check changed", [("DataLake/imgs/photo.jpg", "0" * 64)], runner._read_image
        )
        is None
    )
    with patch("talos.backends.pi_local.run_pi") as run_pi_mock:
        missing_reply = runner.run_turn(sandbox, "Check missing", attachments=["DataLake/imgs/missing.jpg"])
    assert "could not be opened" in missing_reply.lower() or "photo" in missing_reply.lower()
    run_pi_mock.assert_not_called()


def test_normalize_jpeg_for_model_converts_progressive_only() -> None:
    import io

    from PIL import Image

    from talos.photo_tools import normalize_jpeg_for_model

    img = Image.new("RGB", (32, 24), color=(10, 120, 200))

    baseline_buf = io.BytesIO()
    img.save(baseline_buf, format="JPEG", progressive=False)
    baseline = baseline_buf.getvalue()
    assert normalize_jpeg_for_model(baseline) == baseline

    # Non-progressive JPEG containing 0xFFC2 inside a comment segment passes through unchanged.
    comment_buf = io.BytesIO()
    img.save(comment_buf, format="JPEG", progressive=False, comment=b"\xff\xc2")
    with_comment = comment_buf.getvalue()
    assert b"\xff\xc2" in with_comment
    assert normalize_jpeg_for_model(with_comment) == with_comment

    # Progressive JPEG is re-encoded as baseline JPEG with the same dimensions.
    prog_buf = io.BytesIO()
    img.save(prog_buf, format="JPEG", progressive=True)
    progressive = prog_buf.getvalue()
    normalized = normalize_jpeg_for_model(progressive)
    assert normalized != progressive
    with Image.open(io.BytesIO(normalized)) as out:
        assert out.size == (32, 24)
        assert not out.info.get("progressive")


def test_pi_tool_prefix_note_and_unparsed_tool_call_guard(tmp_path: Path) -> None:
    import sqlite3

    store = ConversationStore(tmp_path / "test.db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="Qwen4-35B-FP8"), store)

    leaked = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "<tool_call>\n<function=read_file>\n</function>\n</tool_call>"}],
        },
    }
    captured_sys_prompt: list[str] = []

    def _fake_pi(_root, _prompt, _tools, _execute, **kwargs):
        captured_sys_prompt.append(str(kwargs.get("system_prompt", "")))
        return subprocess.CompletedProcess([], 0, json.dumps(leaked), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi):
        reply = runner.run_turn(sandbox, "Read the note.")

    assert captured_sys_prompt and "mcp__talos__" not in captured_sys_prompt[0]
    assert "unparsed tool call" in reply.lower()
    assert "<tool_call>" not in reply
    with sqlite3.connect(tmp_path / "test.db") as conn:
        status = conn.execute("SELECT status FROM traces ORDER BY created_ts DESC LIMIT 1").fetchone()
    assert status == ("error",)

    # Prose that merely mentions `<tool_call>` (without `<function=`) is not rejected.
    prose = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "The paper notes models wrap calls in `<tool_call>` tags."}],
        },
    }
    with patch(
        "talos.backends.pi_local.run_pi", return_value=subprocess.CompletedProcess([], 0, json.dumps(prose), "")
    ):
        ok_reply = runner.run_turn(sandbox, "Summarize the paper.")
    assert "`<tool_call>`" in ok_reply


def test_pi_retries_unparsed_tool_call_once(tmp_path):
    store = ConversationStore(tmp_path / "test.db")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="inbox", title="Inbox", system_prompt="Forage using `search_vault` and `read_file`."),
    )
    runner = AgentRunner(AgentConfig(backend="pi", base_url="http://127.0.0.1:8000/v1", model="Qwen4-35B-FP8"), store)

    leaked = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "<tool_call>\n<function=search_vault>\n</function>\n</tool_call>"}],
        },
    }
    recovered = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": [{"type": "text", "text": "Saved the seed."}],
        },
    }
    seen_prompts: list[str] = []

    def _retry_pi(_root, _prompt, _tools, _execute, **kwargs):
        seen_prompts.append(str(kwargs.get("system_prompt", "")))
        payload = leaked if len(seen_prompts) == 1 else recovered
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_retry_pi):
        reply = runner.run_turn(sandbox, "Capture this thought.")

    assert reply == "Saved the seed."
    assert len(seen_prompts) == 2
    assert "`search_vault`" in seen_prompts[0]
    assert "`read_file`" in seen_prompts[0]
    assert "mcp__talos__" not in seen_prompts[0]
    assert "raw `<tool_call>` XML" in seen_prompts[1]

    # Do not retry if a tool already executed on the first attempt.
    calls = 0

    def _mutated_then_leaked(_root, _prompt, _tools, execute, **_kwargs):
        nonlocal calls
        calls += 1
        execute("list_files", {})
        return subprocess.CompletedProcess([], 0, json.dumps(leaked), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_mutated_then_leaked):
        failed_reply = runner.run_turn(sandbox, "Check files.")

    assert calls == 1
    assert "unparsed tool call" in failed_reply.lower()
