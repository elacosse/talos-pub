import base64
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from talos.config import ChannelConfig, VaultConfig, load_channels
from talos.conversation_store import ConversationStore
from talos.papers.jobs import PaperJobs
from talos.papers.pipeline import _provider_analysis, analyze_paper
from talos.vault import VaultSandbox


@pytest.mark.parametrize("provider", ["google", "anthropic"])
@pytest.mark.parametrize("source", ["pdf", "web"])
def test_provider_routes_paper_and_records_receipt(tmp_path: Path, monkeypatch, provider: str, source: str) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "google-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-secret")
    store = ConversationStore(tmp_path / "history.db")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(
            name="papers",
            title="Papers",
            paper_analysis_model="model",
            paper_analysis_provider=provider,
            paper_analysis_reasoning="high",
        ),
    )
    jobs = PaperJobs(store.db_path)
    scope = f"papers:{store.get_epoch('papers')}"
    job = jobs.create(scope, "paper", "https://example.com")
    if source == "pdf":
        (tmp_path / "paper.pdf").write_bytes(b"%PDF-1.4\nexample")
        jobs.receipt(scope, job, "pdf_source", {"path": "paper.pdf"})
    else:
        jobs.receipt(scope, job, "web_source", {"text": "Paper text"})
    client = MagicMock()
    client.post.return_value.json.return_value = (
        {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Review"}]}}]}
        if provider == "google"
        else {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Review"}]}
    )
    assert analyze_paper(sandbox, store, job, client=client) == ("Review", None)
    saved = jobs.get(scope, job)
    assert saved is not None
    receipt = saved["receipts"]["paper_analysis"]
    assert receipt["provider"] == provider and receipt["model"] == "model"
    call = client.post.call_args
    assert provider in call.args[0]
    if provider == "google":
        assert call.kwargs["headers"]["x-goog-api-key"] == "google-secret"
        assert call.kwargs["json"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
        parts = call.kwargs["json"]["contents"][0]["parts"]
        if source == "pdf":
            assert base64.b64decode(parts[0]["inline_data"]["data"]).startswith(b"%PDF")
    else:
        assert call.kwargs["headers"]["x-api-key"] == "anthropic-secret"
        assert call.kwargs["json"]["output_config"]["effort"] == "high"
        parts = call.kwargs["json"]["messages"][0]["content"]
        if source == "pdf":
            assert base64.b64decode(parts[0]["source"]["data"]).startswith(b"%PDF")
    assert analyze_paper(sandbox, store, job, client=client) == ("Review", None)
    assert client.post.call_count == 1


@pytest.mark.parametrize(
    "config",
    [
        "paper_analysis_provider: invalid",
        "paper_analysis_provider: 1",
        "paper_analysis_provider: google\npaper_analysis_reasoning: xhigh",
        "paper_analysis_provider: anthropic\npaper_analysis_reasoning: minimal",
    ],
)
def test_provider_settings_reject_invalid_values(tmp_path: Path, config: str) -> None:
    channel = tmp_path / "Agents/Channels/papers"
    channel.mkdir(parents=True)
    (channel / "channel.yaml").write_text(config)
    with pytest.raises(ValueError, match="paper_analysis_"):
        load_channels(VaultConfig(path=tmp_path))


@pytest.mark.parametrize("provider", ["google", "anthropic"])
def test_missing_credentials_and_incomplete_responses_fail(monkeypatch, provider: str) -> None:
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    content = [{"type": "input_text", "text": "paper"}]
    with pytest.raises(ValueError, match="Missing"):
        _provider_analysis(provider, "model", "instructions", content, None, MagicMock())
    monkeypatch.setenv("GOOGLE_API_KEY" if provider == "google" else "ANTHROPIC_API_KEY", "secret")
    client = MagicMock()
    client.post.return_value.json.return_value = (
        {"candidates": [{"finishReason": "MAX_TOKENS"}]} if provider == "google" else {"stop_reason": "max_tokens"}
    )
    with pytest.raises(ValueError, match="did not finish"):
        _provider_analysis(provider, "model", "instructions", content, None, client)
    body = client.post.call_args.kwargs["json"]
    assert "generationConfig" not in body and "output_config" not in body


@pytest.mark.parametrize("provider", ["google", "anthropic"])
def test_valid_provider_reasoning_is_loaded(tmp_path: Path, provider: str) -> None:
    channel = tmp_path / "Agents/Channels/papers"
    channel.mkdir(parents=True)
    (channel / "channel.yaml").write_text(f"paper_analysis_provider: {provider}\npaper_analysis_reasoning: high\n")
    config = load_channels(VaultConfig(path=tmp_path))["papers"]
    assert config.paper_analysis_provider == provider and config.paper_analysis_reasoning == "high"


def test_empty_provider_output_is_not_saved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    store = ConversationStore(tmp_path / "history.db")
    sandbox = VaultSandbox(
        VaultConfig(path=tmp_path),
        ChannelConfig(name="papers", title="Papers", paper_analysis_model="model", paper_analysis_provider="anthropic"),
    )
    jobs = PaperJobs(store.db_path)
    scope = f"papers:{store.get_epoch('papers')}"
    job = jobs.create(scope, "paper", "https://example.com")
    jobs.receipt(scope, job, "web_source", {"text": "Paper text"})
    client = MagicMock()
    client.post.return_value.json.return_value = {
        "stop_reason": "end_turn",
        "content": [{"type": "thinking", "thinking": "secret"}],
    }
    result, error = analyze_paper(sandbox, store, job, client=client)
    assert result is None and error is not None
    saved = jobs.get(scope, job)
    assert saved is not None and "paper_analysis" not in saved["receipts"]
