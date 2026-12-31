"""Host-side OAuth 2.0 credential storage, token refresh, and secret scrubbing for Google Workspace MCP."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

DEFAULT_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"

_TOKEN_RE = re.compile(r"(?:ya29\.|1//)[A-Za-z0-9._-]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_JSON_RE = re.compile(
    r'("(?:access_token|refresh_token|client_secret|requestState)"\s*:\s*")([^"]+)(")',
    re.IGNORECASE,
)


class GoogleMCPError(RuntimeError):
    def __init__(self, message: str, *, category: str = "upstream", uncertain: bool = False) -> None:
        super().__init__(message)
        self.category = category
        self.uncertain = uncertain


def scrub_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    scrubbed = _TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    scrubbed = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", scrubbed)
    scrubbed = _SECRET_JSON_RE.sub(r"\1[REDACTED]\3", scrubbed)
    for secret in extra_secrets:
        if secret:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed


class GoogleOAuthTokenStore:
    """Host-side OAuth 2.0 token loader and refresher stored outside the vault."""

    def __init__(
        self,
        credentials_dir: Path | str,
        *,
        scopes: Iterable[str] = (),
        timeout_seconds: int = 30,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.credentials_dir = Path(credentials_dir)
        self._scopes = tuple(sorted({s.strip() for s in scopes if s.strip()}))
        self.timeout_seconds = timeout_seconds
        self._http_client = http_client
        self._clock = clock
        self._seen_secrets: set[str] = set()
        self._invalid_grant_cache: tuple[int, str] | None = None
        self._lock = threading.RLock()

    @property
    def client_secret_path(self) -> Path:
        return self.credentials_dir / "client_secret.json"

    @property
    def token_path(self) -> Path:
        return self.credentials_dir / "token.json"

    @property
    def scopes(self) -> tuple[str, ...]:
        return self._scopes

    def known_secrets(self) -> tuple[str, ...]:
        return tuple(self._seen_secrets)

    def _remember(self, *values: str | None) -> None:
        for val in values:
            if val:
                self._seen_secrets.add(val)

    def _load_client_credentials(self) -> dict[str, str]:
        if not self.client_secret_path.exists():
            raise GoogleMCPError(
                f"Google MCP OAuth client file not found at '{self.client_secret_path}'. "
                "Follow docs/dev/components/google-mcp.md to configure an OAuth client.",
                category="auth",
            )
        try:
            raw = json.loads(self.client_secret_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GoogleMCPError(
                f"Could not read Google MCP OAuth client file '{self.client_secret_path}'.",
                category="auth",
            ) from exc
        section = raw.get("installed") or raw.get("web") or raw if isinstance(raw, dict) else None
        if not isinstance(section, dict):
            raise GoogleMCPError("Invalid Google MCP OAuth client file structure.", category="auth")
        client_id = str(section.get("client_id") or "").strip()
        client_secret = str(section.get("client_secret") or "").strip()
        if not client_id or not client_secret:
            raise GoogleMCPError("OAuth client file must contain client_id and client_secret.", category="auth")
        self._remember(client_secret)
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": str(section.get("auth_uri") or DEFAULT_OAUTH_AUTH_URL).strip(),
            "token_uri": str(section.get("token_uri") or DEFAULT_OAUTH_TOKEN_URL).strip(),
        }

    def build_authorization_url(self, *, redirect_uri: str = "http://localhost", state: str | None = None) -> str:
        if not self.scopes:
            raise GoogleMCPError(
                "No Google Workspace MCP services are configured in [google_mcp].services.",
                category="auth",
            )
        creds = self._load_client_credentials()
        params: dict[str, str] = {
            "client_id": creds["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
        }
        if state:
            params["state"] = state
        return f"{creds['auth_uri']}?{urllib.parse.urlencode(params)}"

    def _write_token(self, token_data: dict[str, Any]) -> None:
        with self._lock:
            self.credentials_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.token_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(token_data, indent=2), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            tmp_path.replace(self.token_path)
            self._invalid_grant_cache = None

    def _post_token_request(self, token_uri: str, form: dict[str, str]) -> dict[str, Any]:
        client = self._http_client or httpx.Client(timeout=self.timeout_seconds)
        close_after = self._http_client is None
        try:
            resp = client.post(token_uri, data=form, timeout=self.timeout_seconds)
        except httpx.TimeoutException as exc:
            raise GoogleMCPError(
                f"Google OAuth token request timed out after {self.timeout_seconds}s.",
                category="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            detail = scrub_secrets(str(exc), self.known_secrets())
            raise GoogleMCPError(f"Google OAuth token request failed: {detail}", category="transport") from exc
        finally:
            if close_after:
                client.close()

        if resp.status_code >= 400:
            detail = scrub_secrets(resp.text.strip() or f"HTTP {resp.status_code}", self.known_secrets())
            raise GoogleMCPError(
                f"Google MCP OAuth error ({resp.status_code}): {detail}. Re-authorize with `talos google-mcp auth`.",
                category="auth",
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise GoogleMCPError("Google OAuth returned invalid JSON.", category="auth") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
            raise GoogleMCPError("Google OAuth response did not include an access_token.", category="auth")
        return payload

    def exchange_code(self, code: str, *, redirect_uri: str = "http://localhost") -> dict[str, Any]:
        creds = self._load_client_credentials()
        payload = self._post_token_request(
            creds["token_uri"],
            {
                "code": code.strip(),
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        expires_in = int(payload.get("expires_in", 3600))
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": str(payload.get("refresh_token") or ""),
            "expires_at": self._clock() + expires_in,
            "token_uri": creds["token_uri"],
            "scopes": list(self.scopes),
        }
        self._remember(token_data["access_token"], token_data["refresh_token"])
        self._write_token(token_data)
        return {
            "token_path": str(self.token_path),
            "scopes": token_data["scopes"],
            "expires_at": token_data["expires_at"],
        }

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            return self._get_access_token_locked(force_refresh=force_refresh)

    def _get_access_token_locked(self, *, force_refresh: bool = False) -> str:
        if not self.token_path.exists():
            raise GoogleMCPError(
                f"Google MCP OAuth token not found at '{self.token_path}'. "
                "Authorize first with `talos google-mcp auth`.",
                category="auth",
            )
        try:
            token_mtime_ns = self.token_path.stat().st_mtime_ns
            token_data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GoogleMCPError(
                f"Could not read Google MCP OAuth token at '{self.token_path}'.",
                category="auth",
            ) from exc
        if not isinstance(token_data, dict):
            raise GoogleMCPError("Invalid Google MCP OAuth token file.", category="auth")

        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        self._remember(access_token, refresh_token)
        expires_at = float(token_data.get("expires_at") or 0.0)
        if not force_refresh and access_token and expires_at > self._clock() + 60.0:
            return access_token

        if not refresh_token:
            raise GoogleMCPError(
                "Google MCP access token expired and no refresh_token is stored. "
                "Re-authorize with `talos google-mcp auth`.",
                category="auth",
            )
        if self._invalid_grant_cache is not None and self._invalid_grant_cache[0] == token_mtime_ns:
            raise GoogleMCPError(self._invalid_grant_cache[1], category="auth")
        creds = self._load_client_credentials()
        token_uri = str(token_data.get("token_uri") or creds["token_uri"]).strip()
        try:
            refreshed = self._post_token_request(
                token_uri,
                {
                    "client_id": creds["client_id"],
                    "client_secret": creds["client_secret"],
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except GoogleMCPError as exc:
            if "invalid_grant" in str(exc):
                self._invalid_grant_cache = (token_mtime_ns, str(exc))
            raise
        new_access = str(refreshed["access_token"])
        new_refresh = str(refreshed.get("refresh_token") or refresh_token)
        expires_in = int(refreshed.get("expires_in", 3600))
        updated = {
            **token_data,
            "access_token": new_access,
            "refresh_token": new_refresh,
            "expires_at": self._clock() + expires_in,
            "token_uri": token_uri,
        }
        self._remember(new_access, new_refresh)
        self._write_token(updated)
        return new_access
