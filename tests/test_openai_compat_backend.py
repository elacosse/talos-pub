from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from openai import OpenAIError

from talos.agent import AgentRunner
from talos.config import AgentConfig, ChannelConfig, VaultConfig, load_config
from talos.conversation_store import ConversationStore
from talos.vault import VaultSandbox


def _chat_response(content: str | None = "Hello", tool_calls: list[object] | None = None) -> SimpleNamespace:
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _tool_call(call_id: str, name: str, arguments: str | None) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


def test_agent_config_api_key_env_parsing_and_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        """
[agent]
backend = "openai-compat"
model = "qwen2.5:14b"
base_url = "http://127.0.0.1:11434/v1"
api_key_env = "CUSTOM_LLM_KEY"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.agent.backend == "openai-compat"
    assert cfg.agent.api_key_env == "CUSTOM_LLM_KEY"

    monkeypatch.delenv("CUSTOM_LLM_KEY", raising=False)
    with pytest.raises(ValueError, match="CUSTOM_LLM_KEY"):
        cfg.agent.resolve_api_key()

    monkeypatch.setenv("CUSTOM_LLM_KEY", "secret-token")
    assert cfg.agent.resolve_api_key() == "secret-token"

    # Without api_key_env: custom base_url falls back to OPENAI_API_KEY or "local"
    local_cfg = AgentConfig(backend="openai-compat", model="local-model", base_url="http://127.0.0.1:11434/v1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert local_cfg.resolve_api_key() == "local"
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    assert local_cfg.resolve_api_key() == "oa-key"

    # Default OpenAI endpoint without api_key_env returns None
    default_cfg = AgentConfig(backend="openai", model="gpt-4o")
    assert default_cfg.resolve_api_key() is None

    # Invalid api_key_env fails fast
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[agent]\napi_key_env = "   "\n', encoding="utf-8")
    with pytest.raises(ValueError, match="agent.api_key_env"):
        load_config(bad_cfg)


def test_agent_runner_openai_client_uses_resolved_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    runner = AgentRunner(
        AgentConfig(backend="openai-compat", model="llama3", base_url="http://127.0.0.1:11434/v1"),
        store,
    )
    with patch("talos.agent.OpenAI") as mock_openai:
        runner._get_openai_client()
    mock_openai.assert_called_once_with(base_url="http://127.0.0.1:11434/v1", api_key="local")

    default_runner = AgentRunner(AgentConfig(backend="openai", model="gpt-4o"), store)
    with patch("talos.agent.OpenAI") as mock_openai:
        default_runner._get_openai_client()
    mock_openai.assert_called_once_with(base_url=None)


def test_openai_compat_tool_calls_images_and_reasoning(tmp_path: Path) -> None:
    (tmp_path / "DataLake" / "imgs").mkdir(parents=True)
    img = tmp_path / "DataLake" / "imgs" / "pic.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 16)
    (tmp_path / "Notes").mkdir()
    (tmp_path / "Notes" / "a.md").write_text("hello vault", encoding="utf-8")

    client = MagicMock()
    client.chat.completions.create.side_effect = [
        _chat_response(
            content="",
            tool_calls=[
                _tool_call("call_1", "read_file", json.dumps({"rel_path": "Notes/a.md"})),
                _tool_call("call_2", "list_files", "{bad json"),
            ],
        ),
        _chat_response(content="Done reading."),
    ]
    store = ConversationStore(tmp_path / "talos.db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    runner = AgentRunner(
        AgentConfig(
            backend="openai-compat",
            model="qwen2.5:14b",
            base_url="http://127.0.0.1:11434/v1",
            reasoning="off",
        ),
        store,
        openai_client=client,
    )
    with patch("talos.backends.openai.normalize_jpeg_for_model", side_effect=lambda b: b):
        reply = runner.run_turn(sandbox, "Check note and photo", attachments=["DataLake/imgs/pic.jpg"])

    assert reply == "Done reading."
    first_call = client.chat.completions.create.call_args_list[0].kwargs
    assert first_call["reasoning_effort"] == "none"
    user_content = first_call["messages"][2]["content"]
    assert user_content[0]["type"] == "text"
    assert user_content[1]["type"] == "image_url"
    assert user_content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_openai_compat_step_limit_and_errors(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))

    # 1. Step limit without operational step_limit prompt
    client_no_prompt = MagicMock()
    client_no_prompt.chat.completions.create.return_value = _chat_response(
        content=None,
        tool_calls=[_tool_call("c1", "list_files", "{}")],
    )
    runner = AgentRunner(
        AgentConfig(backend="openai-compat", model="local-m", base_url="http://127.0.0.1:8080/v1"),
        store,
        openai_client=client_no_prompt,
    )
    assert runner.run_turn(sandbox, "loop", max_steps=1).startswith("Tool-step limit reached.")

    # 2. Step limit with prompt + successful summary
    prompts_dir = tmp_path / "Agents" / "Prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "operational.yaml").write_text('step_limit: "Summarize now."\n', encoding="utf-8")
    client_summary = MagicMock()
    client_summary.chat.completions.create.side_effect = [
        _chat_response(content="", tool_calls=[_tool_call("c1", "list_files", "{}")]),
        _chat_response(content="Summary ok."),
    ]
    runner_sum = AgentRunner(
        AgentConfig(backend="openai-compat", model="local-m", base_url="http://127.0.0.1:8080/v1"),
        store,
        openai_client=client_summary,
    )
    assert "Summary ok." in runner_sum.run_turn(sandbox, "loop", max_steps=1)

    # 3. Step limit with prompt + OpenAIError during summary
    client_sum_err = MagicMock()
    client_sum_err.chat.completions.create.side_effect = [
        _chat_response(content="", tool_calls=[_tool_call("c1", "list_files", "{}")]),
        OpenAIError("boom"),
    ]
    runner_err = AgentRunner(
        AgentConfig(backend="openai-compat", model="local-m", base_url="http://127.0.0.1:8080/v1"),
        store,
        openai_client=client_sum_err,
    )
    assert "Unable to summarize" in runner_err.run_turn(sandbox, "loop", max_steps=1)

    # 4. Empty choices raises RuntimeError and records error trace
    client_empty = MagicMock()
    client_empty.chat.completions.create.return_value = SimpleNamespace(choices=[])
    runner_empty = AgentRunner(
        AgentConfig(backend="openai-compat", model="local-m", base_url="http://127.0.0.1:8080/v1"),
        store,
        openai_client=client_empty,
    )
    with pytest.raises(RuntimeError, match="no choices"):
        runner_empty.run_turn(sandbox, "hi")


def test_openai_compat_heartbeat_and_pi_api_key_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ConversationStore(tmp_path / "talos.db")
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="general", title="General"))
    client = MagicMock()
    client.chat.completions.create.return_value = _chat_response(content="[SILENT]")
    runner = AgentRunner(
        AgentConfig(backend="openai-compat", model="local-m", base_url="http://127.0.0.1:11434/v1"),
        store,
        openai_client=client,
    )
    assert runner.run_heartbeat(sandbox, "heartbeat") is None

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-secret")
    pi_runner = AgentRunner(
        AgentConfig(
            backend="pi",
            model="model-x",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
        ),
        store,
    )
    with patch("talos.backends.pi_local.run_pi") as mock_run_pi:
        mock_run_pi.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Hi"}]},
                }
            ).encode(),
            stderr=b"",
        )
        assert pi_runner.run_turn(sandbox, "hello") == "Hi"
    assert mock_run_pi.call_args.kwargs["api_key"] == "or-secret"
