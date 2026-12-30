from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class GoogleMCPServiceSpec:
    name: str
    default_url: str
    readwrite_scopes: tuple[str, ...]
    readonly_scopes: tuple[str, ...]


GOOGLE_MCP_SERVICES: dict[str, GoogleMCPServiceSpec] = {
    "calendar": GoogleMCPServiceSpec(
        name="calendar",
        default_url="https://calendarmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/calendar",),
        readonly_scopes=("https://www.googleapis.com/auth/calendar.readonly",),
    ),
    "gmail": GoogleMCPServiceSpec(
        name="gmail",
        default_url="https://gmailmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/gmail.modify",),
        readonly_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
    ),
    "drive": GoogleMCPServiceSpec(
        name="drive",
        default_url="https://drivemcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/drive",),
        readonly_scopes=("https://www.googleapis.com/auth/drive.readonly",),
    ),
    "docs": GoogleMCPServiceSpec(
        name="docs",
        default_url="https://docsmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/documents",),
        readonly_scopes=("https://www.googleapis.com/auth/documents.readonly",),
    ),
    "sheets": GoogleMCPServiceSpec(
        name="sheets",
        default_url="https://sheetsmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/spreadsheets",),
        readonly_scopes=("https://www.googleapis.com/auth/spreadsheets.readonly",),
    ),
    "slides": GoogleMCPServiceSpec(
        name="slides",
        default_url="https://slidesmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/presentations",),
        readonly_scopes=("https://www.googleapis.com/auth/presentations.readonly",),
    ),
    "tasks": GoogleMCPServiceSpec(
        name="tasks",
        default_url="https://tasksmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/tasks",),
        readonly_scopes=("https://www.googleapis.com/auth/tasks.readonly",),
    ),
    "chat": GoogleMCPServiceSpec(
        name="chat",
        default_url="https://chatmcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/chat.messages",),
        readonly_scopes=("https://www.googleapis.com/auth/chat.messages.readonly",),
    ),
    "workspace": GoogleMCPServiceSpec(
        name="workspace",
        default_url="https://workspacemcp.googleapis.com/mcp/v1",
        readwrite_scopes=("https://www.googleapis.com/auth/drive.readonly",),
        readonly_scopes=("https://www.googleapis.com/auth/drive.readonly",),
    ),
}

VALID_GOOGLE_MCP_SERVICES: frozenset[str] = frozenset(GOOGLE_MCP_SERVICES)


def get_service_spec(service: str) -> GoogleMCPServiceSpec:
    spec = GOOGLE_MCP_SERVICES.get(service)
    if spec is None:
        valid = ", ".join(sorted(GOOGLE_MCP_SERVICES))
        raise ValueError(f"Unknown Google MCP service '{service}'. Valid services: {valid}")
    return spec


@dataclass(slots=True)
class GoogleMCPServiceOverride:
    readonly: bool | None = None
    url: str | None = None
    scopes: list[str] | None = None


@dataclass(slots=True)
class GoogleMCPConfig:
    enabled: bool = False
    credentials_dir: str = "/data/google-workspace-mcp"
    services: list[str] = field(default_factory=list)
    readonly: bool = False
    approval_ttl_minutes: int = 15
    timeout_seconds: int = 30
    service_overrides: dict[str, GoogleMCPServiceOverride] = field(default_factory=dict)

    def service_readonly(self, service: str) -> bool:
        override = self.service_overrides.get(service)
        if override is not None and override.readonly is not None:
            return self.readonly or override.readonly
        return self.readonly

    def service_url(self, service: str) -> str:
        spec = get_service_spec(service)
        override = self.service_overrides.get(service)
        if override is not None and override.url:
            return override.url
        return spec.default_url

    def service_scopes(self, service: str) -> tuple[str, ...]:
        spec = get_service_spec(service)
        override = self.service_overrides.get(service)
        if override is not None and override.scopes:
            return tuple(override.scopes)
        return spec.readonly_scopes if self.service_readonly(service) else spec.readwrite_scopes

    def enabled_scopes(self) -> tuple[str, ...]:
        scopes: set[str] = set()
        for service in self.services:
            scopes.update(self.service_scopes(service))
        return tuple(sorted(scopes))
