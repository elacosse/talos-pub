from __future__ import annotations

from pathlib import Path

import pytest

from talos.config import VaultConfig, load_channels, load_config
from talos.google_mcp.registry import (
    GOOGLE_MCP_SERVICES,
    GoogleMCPConfig,
    GoogleMCPServiceOverride,
    get_service_spec,
)


def test_registry_specs_and_helpers() -> None:
    assert {"calendar", "gmail", "drive", "docs", "sheets", "slides", "tasks", "chat", "workspace"} <= set(
        GOOGLE_MCP_SERVICES
    )
    cal = get_service_spec("calendar")
    assert cal.default_url == "https://calendarmcp.googleapis.com/mcp/v1"
    with pytest.raises(ValueError, match="Unknown Google MCP service"):
        get_service_spec("unknown")

    cfg = GoogleMCPConfig(
        enabled=True,
        services=["calendar", "gmail"],
        readonly=False,
        service_overrides={
            "gmail": GoogleMCPServiceOverride(readonly=True),
            "calendar": GoogleMCPServiceOverride(
                url="https://custom.googleapis.com/mcp/v1",
                scopes=["https://www.googleapis.com/auth/calendar.events"],
            ),
        },
    )
    assert cfg.service_readonly("calendar") is False
    assert cfg.service_readonly("gmail") is True
    assert cfg.service_url("calendar") == "https://custom.googleapis.com/mcp/v1"
    assert cfg.service_url("gmail") == "https://gmailmcp.googleapis.com/mcp/v1"
    assert cfg.service_scopes("calendar") == ("https://www.googleapis.com/auth/calendar.events",)
    assert cfg.service_scopes("gmail") == ("https://www.googleapis.com/auth/gmail.readonly",)
    assert cfg.enabled_scopes() == (
        "https://www.googleapis.com/auth/calendar.events",
        "https://www.googleapis.com/auth/gmail.readonly",
    )

    ro_cfg = GoogleMCPConfig(
        enabled=True,
        services=["gmail"],
        readonly=True,
        service_overrides={"gmail": GoogleMCPServiceOverride(readonly=False)},
    )
    assert ro_cfg.service_readonly("gmail") is True


def test_load_config_google_mcp_defaults_and_full(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("", encoding="utf-8")
    defaults = load_config(cfg_file)
    assert defaults.google_mcp.enabled is False
    assert defaults.google_mcp.services == []
    assert defaults.google_mcp.credentials_dir == "/data/google-workspace-mcp"
    assert defaults.google_mcp.approval_ttl_minutes == 15
    assert defaults.google_mcp.timeout_seconds == 30

    cfg_file.write_text(
        """
[google_mcp]
enabled = true
credentials_dir = "/srv/gws"
services = ["calendar", "gmail", "calendar"]
readonly = false
approval_ttl_minutes = 20
timeout_seconds = 45

[google_mcp.service_overrides.gmail]
readonly = true
url = "https://gmailmcp.googleapis.com/mcp/v1"
scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
""",
        encoding="utf-8",
    )
    loaded = load_config(cfg_file)
    assert loaded.google_mcp.enabled is True
    assert loaded.google_mcp.credentials_dir == "/srv/gws"
    assert loaded.google_mcp.services == ["calendar", "gmail"]
    assert loaded.google_mcp.approval_ttl_minutes == 20
    assert loaded.google_mcp.timeout_seconds == 45
    assert loaded.google_mcp.service_readonly("gmail") is True
    assert loaded.google_mcp.service_readonly("calendar") is False

    cfg_file.write_text(
        """
[google_mcp]
enabled = true
services = ["gmail"]

[google_mcp.service_overrides.gmail]
readonly = true
""",
        encoding="utf-8",
    )
    loaded_min = load_config(cfg_file)
    assert loaded_min.google_mcp.service_readonly("gmail") is True

    # Verify checked-in example configs load cleanly
    repo_root = Path(__file__).resolve().parents[1]
    assert load_config(repo_root / "config" / "config.example.toml").google_mcp.services == ["calendar"]


@pytest.mark.parametrize(
    ("toml_text", "match"),
    [
        ('google_mcp = "bad"\n', r"\[google_mcp\] must be a table"),
        ('[google_mcp]\nenabled = "yes"\n', r"google_mcp\.enabled must be a boolean"),
        ('[google_mcp]\nreadonly = "no"\n', r"google_mcp\.readonly must be a boolean"),
        ('[google_mcp]\ncredentials_dir = "   "\n', r"google_mcp\.credentials_dir"),
        ("[google_mcp]\napproval_ttl_minutes = 0\n", r"google_mcp\.approval_ttl_minutes"),
        ("[google_mcp]\napproval_ttl_minutes = true\n", r"google_mcp\.approval_ttl_minutes"),
        ("[google_mcp]\ntimeout_seconds = 0\n", r"google_mcp\.timeout_seconds"),
        ('[google_mcp]\nservices = "calendar"\n', r"google_mcp\.services must be a list"),
        ('[google_mcp]\nservices = [""]\n', r"entries must be non-empty strings"),
        ('[google_mcp]\nservices = ["bogus"]\n', r"Unknown Google MCP service 'bogus'"),
        ('[google_mcp]\nservice_overrides = "bad"\n', r"google_mcp\.service_overrides must be a table"),
        ("[google_mcp.service_overrides.bogus]\nreadonly = true\n", r"Unknown Google MCP service 'bogus'"),
        ('[google_mcp.service_overrides]\ngmail = "bad"\n', r"service_overrides\.gmail must be a table"),
        ('[google_mcp.service_overrides.gmail]\nreadonly = "yes"\n', r"readonly must be a boolean"),
        ('[google_mcp.service_overrides.gmail]\nurl = ""\n', r"valid https URL"),
        ('[google_mcp.service_overrides.gmail]\nurl = "http://insecure.example/mcp"\n', r"valid https URL"),
        ("[google_mcp.service_overrides.gmail]\nscopes = []\n", r"non-empty list of strings"),
    ],
)
def test_load_config_google_mcp_validation_errors(tmp_path: Path, toml_text: str, match: str) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(toml_text, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        load_config(cfg_file)


def test_load_channels_google_mcp(tmp_path: Path) -> None:
    ch_dir = tmp_path / "Agents" / "Channels" / "gtd"
    ch_dir.mkdir(parents=True)
    (ch_dir / "channel.yaml").write_text("title: GTD\ngoogle_mcp:\n  - calendar\n  - gmail\n  - calendar\n")
    channels = load_channels(VaultConfig(path=tmp_path))
    assert channels["gtd"].google_mcp == ["calendar", "gmail"]

    (ch_dir / "channel.yaml").write_text("title: GTD\ngoogle_mcp:\n  - bogus\n")
    with pytest.raises(ValueError, match="Unknown Google MCP service 'bogus'"):
        load_channels(VaultConfig(path=tmp_path))
