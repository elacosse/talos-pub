from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from talos.cli import _extract_oauth_code, app
from talos.google_mcp.auth import GoogleMCPError, GoogleOAuthTokenStore


def test_extract_oauth_code() -> None:
    assert _extract_oauth_code("4/raw-code") == "4/raw-code"
    assert _extract_oauth_code("http://localhost/?code=4%2Ffrom-url&scope=x") == "4/from-url"


def test_google_mcp_auth_cli(tmp_path: Path) -> None:
    creds_dir = tmp_path / "creds"
    creds_dir.mkdir()
    (creds_dir / "client_secret.json").write_text(
        json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[google_mcp]
enabled = true
credentials_dir = "{creds_dir.as_posix()}"
services = ["calendar", "gmail"]
""",
        encoding="utf-8",
    )
    runner = CliRunner()

    with patch.object(
        GoogleOAuthTokenStore,
        "exchange_code",
        return_value={"token_path": str(creds_dir / "token.json"), "scopes": ["s1", "s2"], "expires_at": 9999},
    ):
        res = runner.invoke(
            app,
            ["google-mcp", "auth", "--config", str(cfg_path), "--code", "http://localhost/?code=abc123"],
        )
    assert res.exit_code == 0
    assert "Saved OAuth token" in res.output

    # Empty code / missing code param fails cleanly
    bad_url = runner.invoke(
        app,
        ["google-mcp", "auth", "--config", str(cfg_path), "--code", "http://localhost/?scope=x"],
    )
    assert bad_url.exit_code == 1
    assert "does not contain a 'code'" in bad_url.output

    empty = runner.invoke(app, ["google-mcp", "auth", "--config", str(cfg_path), "--code", "   "])
    assert empty.exit_code == 1

    # No services configured fails cleanly on build_authorization_url
    cfg_empty = tmp_path / "empty.toml"
    cfg_empty.write_text(f'[google_mcp]\nenabled = true\ncredentials_dir = "{creds_dir.as_posix()}"\nservices = []\n')
    no_svc = runner.invoke(app, ["google-mcp", "auth", "--config", str(cfg_empty), "--code", "abc"])
    assert no_svc.exit_code == 1

    # Exchange error exits cleanly
    with patch.object(GoogleOAuthTokenStore, "exchange_code", side_effect=GoogleMCPError("bad grant", category="auth")):
        err = runner.invoke(app, ["google-mcp", "auth", "--config", str(cfg_path), "--code", "abc"])
    assert err.exit_code == 1
    assert "bad grant" in err.output
