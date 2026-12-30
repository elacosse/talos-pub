from pathlib import Path
from unittest.mock import patch

import pytest

from talos.config import ChannelConfig, VaultConfig
from talos.papers.download import acquire_pdf, safe_get
from talos.vault import VaultSandbox


def test_resolves_html_pdf_and_deduplicates(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    with patch(
        "talos.papers.download.safe_get",
        side_effect=[
            ("https://example.org/article", "text/html", b'<meta name="citation_pdf_url" content="/paper.pdf">'),
            ("https://example.org/paper.pdf", "application/pdf", b"%PDF-1.4\ncontent"),
        ]
        * 2,
    ):
        a = acquire_pdf(sandbox, "https://example.org/article")
        b = acquire_pdf(sandbox, "https://example.org/article")
    assert a == b
    assert (tmp_path / a).read_bytes().startswith(b"%PDF-")


def test_rejects_private_resolution() -> None:
    with patch("talos.papers.download.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
        with pytest.raises(PermissionError):
            safe_get("https://example.org/file.pdf")
    with patch("talos.papers.download.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("224.0.0.1", 443))]):
        with pytest.raises(PermissionError):
            safe_get("https://example.org/file.pdf")


def test_respects_vault_restrictions(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    with patch(
        "talos.papers.download.safe_get", return_value=("https://example.org/x.pdf", "application/pdf", b"%PDF-1.4")
    ):
        assert acquire_pdf(sandbox, "https://example.org/x.pdf").startswith("DataLake/Papers/")


def test_redirects_are_revalidated_and_download_is_bounded() -> None:
    from unittest.mock import MagicMock

    with (
        patch("talos.papers.download.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
        patch("talos.papers.download._PinnedHTTPSConnection") as connection,
    ):
        redirect = MagicMock(status=302)
        redirect.getheader.return_value = "https://127.0.0.1/private"
        connection.return_value.getresponse.return_value = redirect
        with patch(
            "talos.papers.download.socket.getaddrinfo",
            side_effect=[[(2, 1, 6, "", ("93.184.216.34", 443))], [(2, 1, 6, "", ("127.0.0.1", 443))]],
        ):
            with pytest.raises(PermissionError):
                safe_get("https://example.org/start")
        response = MagicMock(status=200)
        response.getheader.return_value = "application/pdf"
        response.read.return_value = b"%PDF-example"
        connection.return_value.getresponse.return_value = response
        assert safe_get("https://example.org/p.pdf")[2] == b"%PDF-example"
        connection.return_value.close.assert_called()


@pytest.mark.parametrize("url", ["http://example.org/a", "https://user@example.org/a", "https://example.org:8443/a"])
def test_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        safe_get(url)


def test_missing_or_invalid_pdf_is_not_saved(tmp_path: Path) -> None:
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    with patch("talos.papers.download.safe_get", return_value=("https://example.org", "text/html", b"no pdf")):
        with pytest.raises(ValueError, match="No PDF link"):
            acquire_pdf(sandbox, "https://example.org")
    with patch("talos.papers.download.safe_get", return_value=("https://example.org", "application/pdf", b"invalid")):
        with pytest.raises(ValueError, match="did not return a PDF"):
            acquire_pdf(sandbox, "https://example.org")


def test_pinned_tls_uses_verified_host_and_closes_on_failure() -> None:
    from unittest.mock import MagicMock

    from talos.papers.download import _PinnedHTTPSConnection

    sock = MagicMock()
    with patch("talos.papers.download.socket.create_connection", return_value=sock):
        conn = _PinnedHTTPSConnection("example.org", "93.184.216.34")
        context = MagicMock()
        conn.tls_context = context
        conn.connect()
        context.wrap_socket.assert_called_with(sock, server_hostname="example.org")
        context.wrap_socket.side_effect = OSError("TLS error")
        with pytest.raises(OSError, match="TLS"):
            conn.connect()
        sock.close.assert_called_once()


def test_fetch_handles_status_redirect_and_size_limits() -> None:
    from unittest.mock import MagicMock

    addresses = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with (
        patch("talos.papers.download.socket.getaddrinfo", return_value=addresses),
        patch("talos.papers.download._PinnedHTTPSConnection") as connection,
        patch("talos.papers.download.MAX_DOWNLOAD", 10),
    ):
        response = MagicMock(status=301)
        response.getheader.return_value = None
        connection.return_value.getresponse.return_value = response
        with pytest.raises(ValueError, match="no location"):
            safe_get("https://example.org/")
        response.getheader.return_value = "/again"
        with pytest.raises(ValueError, match="Too many redirects"):
            safe_get("https://example.org/")
        response.status = 403
        with pytest.raises(ValueError, match="403"):
            safe_get("https://example.org/")
        response.status = 200
        response.getheader.return_value = "application/pdf"
        response.read.return_value = b"x" * 11
        with pytest.raises(ValueError, match="size limit"):
            safe_get("https://example.org/?id=1")
        connection.return_value.request.assert_called_with(
            "GET", "/?id=1", headers={"User-Agent": "TalosPaperReader/1.0", "Accept": "application/pdf,text/html"}
        )


def test_metadata_ignores_non_pdf_tags(tmp_path: Path) -> None:
    sb = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    html = b'<meta name="description" content="x"><meta name="citation_pdf_url" content="/paper.pdf">'
    with patch(
        "talos.papers.download.safe_get",
        side_effect=[
            ("https://example.org/a", "text/html", html),
            ("https://example.org/paper.pdf", "application/pdf", b"%PDF-test"),
        ],
    ):
        assert (tmp_path / acquire_pdf(sb, "https://example.org/a")).read_bytes() == b"%PDF-test"


def test_atomic_storage_handles_write_failure_and_race(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from talos.papers.download import save_pdf

    sb = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="papers", title="Papers"))
    with patch("talos.papers.download.os.link", side_effect=FileExistsError):
        save_pdf(sb, b"%PDF-race")
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.name = str(tmp_path / "temp")
    (tmp_path / "temp").touch()
    fake.write.side_effect = OSError("disk full")
    with patch("talos.papers.download.tempfile.NamedTemporaryFile", return_value=fake):
        with pytest.raises(OSError, match="disk full"):
            save_pdf(sb, b"%PDF-fail")
    assert not (tmp_path / "temp").exists()


def test_general_fetch_safely_follows_public_redirects_and_rejects_private_targets(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="gtd", title="GTD"))
    public = [(2, 1, 6, "", ("93.184.216.34", 443))]
    private = [(2, 1, 6, "", ("127.0.0.1", 443))]
    redirect = MagicMock(status=302)
    redirect.getheader.return_value = "https://destination.example/video"
    final = MagicMock(status=200)
    final.getheader.return_value = "text/html; charset=utf-8"
    final.read.return_value = b"<html><title>Video</title><body>Public content</body></html>"
    with (
        patch("talos.papers.download.socket.getaddrinfo", side_effect=[public, public]),
        patch("talos.papers.download._PinnedHTTPSConnection") as connection,
    ):
        connection.return_value.getresponse.side_effect = [redirect, final]
        result = sandbox.fetch_url("https://tracking.example/start")
        assert "Video Public content" in result
    redirect.getheader.return_value = "https://internal.example/private"
    with (
        patch("talos.papers.download.socket.getaddrinfo", side_effect=[public, private]),
        patch("talos.papers.download._PinnedHTTPSConnection") as connection,
    ):
        connection.return_value.getresponse.return_value = redirect
        with pytest.raises(PermissionError):
            sandbox.fetch_url("https://tracking.example/start")


def test_public_http_fetch_uses_pinned_address_and_limits_response() -> None:
    from unittest.mock import MagicMock

    from talos.papers.download import _PinnedHTTPConnection

    sock = MagicMock()
    with patch("talos.papers.download.socket.create_connection", return_value=sock) as connect:
        client = _PinnedHTTPConnection("example.org", "93.184.216.34", timeout=3)
        client.connect()
        connect.assert_called_once_with(("93.184.216.34", 80), timeout=3)
        assert client.sock is sock
    response = MagicMock(status=200)
    response.getheader.return_value = "text/plain"
    response.read.return_value = b"hello"
    with (
        patch("talos.papers.download.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]),
        patch("talos.papers.download._PinnedHTTPConnection") as connection,
    ):
        connection.return_value.getresponse.return_value = response
        assert safe_get("http://example.org/path", allow_http=True, timeout=3, max_bytes=10)[2] == b"hello"
        response.read.assert_called_once_with(11)
