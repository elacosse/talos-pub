"""Acquire open-access PDFs while pinning validated public network addresses."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import os
import socket
import ssl
import tempfile
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ..vault import VaultSandbox

MAX_DOWNLOAD = 100 * 1024 * 1024


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, timeout: float = 20) -> None:
        self.tls_context = ssl.create_default_context()
        super().__init__(host, 443, timeout=timeout, context=self.tls_context)
        self.ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self.ip, 443), timeout=self.timeout)
        try:
            self.sock = self.tls_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, timeout: float = 20) -> None:
        super().__init__(host, 80, timeout=timeout)
        self.ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self.ip, 80), timeout=self.timeout)


def safe_get(
    url: str, *, allow_http: bool = False, timeout: float = 20, max_bytes: int | None = None
) -> tuple[str, str, bytes]:
    """Fetch public content, validating and pinning DNS on each redirect."""
    for _ in range(6):
        parsed = urlsplit(url)
        is_https = parsed.scheme == "https"
        port = 443 if is_https else 80
        if (
            (not is_https and not (allow_http and parsed.scheme == "http"))
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, port)
        ):
            raise ValueError("Only HTTPS URLs on port 443 without credentials are supported")
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        ips = {str(item[4][0]) for item in addresses}
        if not ips or any(not (address := ipaddress.ip_address(ip)).is_global or address.is_multicast for ip in ips):
            raise PermissionError("URL does not resolve exclusively to public addresses")
        connection = _PinnedHTTPSConnection if is_https else _PinnedHTTPConnection
        conn = connection(parsed.hostname, min(ips), timeout=timeout)
        try:
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            conn.request(
                "GET", target, headers={"User-Agent": "TalosPaperReader/1.0", "Accept": "application/pdf,text/html"}
            )
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise ValueError("Redirect has no location")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f"Paper download returned HTTP {response.status}")
            kind = response.getheader("Content-Type", "").split(";", 1)[0].lower()
            limit = 2 * 1024 * 1024 if kind == "text/html" else MAX_DOWNLOAD
            if max_bytes is not None:
                limit = min(limit, max_bytes)
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("Paper response exceeds size limit")
            return url, kind, body
        finally:
            conn.close()
    raise ValueError("Too many redirects")


class _PdfMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.url = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag.lower() == "meta" and (values.get("name") or "").lower() == "citation_pdf_url":
            self.url = values.get("content") or ""


def acquire_pdf(sandbox: VaultSandbox, url: str) -> str:
    """Find and save a PDF in the channel's permitted DataLake/Papers directory."""
    final_url, kind, data = safe_get(url)
    if not data.startswith(b"%PDF-") and kind in ("text/html", "application/xhtml+xml"):
        parser = _PdfMetadata()
        parser.feed(data.decode("utf-8", errors="replace"))
        if not parser.url:
            raise ValueError("No PDF link found on the paper page")
        final_url, kind, data = safe_get(urljoin(final_url, parser.url))
    return save_pdf(sandbox, data)


def save_pdf(sandbox: VaultSandbox, data: bytes) -> str:
    if not data.startswith(b"%PDF-"):
        raise ValueError("The paper source did not return a PDF")
    digest = hashlib.sha256(data).hexdigest()
    rel_path = f"DataLake/Papers/{digest}.pdf"
    target = sandbox.resolve_path(rel_path, for_write=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
            tmp = out.name
            try:
                out.write(data)
            except BaseException:
                os.unlink(tmp)
                raise
        try:
            os.link(tmp, target)
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp)
    return rel_path
