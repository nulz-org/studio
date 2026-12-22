"""HTTPS-only transport helpers, TLS context, redirect policy, and bounded stream reading."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import logfile as dashboard_log
from nulz._updater_types import (
    DOWNLOAD_CHUNK_BYTES,
    MAX_DOWNLOAD_BYTES,
    MAX_REDIRECTS,
    NetworkUpdateError,
    ReleaseAsset,
    UpdateCancelledError,
    UpdateError,
    is_allowed_api_host,
    validate_https_url,
)

if TYPE_CHECKING:
    import http.client as http_client
    import threading
    from collections.abc import Callable

LOG = dashboard_log.logger()

_LINK_ENTRY_RE = re.compile(r"<([^>]+)>([^,]*)")
_LINK_REL_RE = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]*)"|([^\s;]+))', re.IGNORECASE)


def _create_ssl_context() -> ssl.SSLContext:
    """Create a strict TLS >= 1.2 SSLContext, with macOS system CA fallback for frozen bundles."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        ca_count = ctx.cert_store_stats().get("x509_ca", 0)
    except Exception:  # noqa: BLE001
        ca_count = 0
    if ca_count == 0:
        for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if Path(candidate).is_file():
                ctx.load_verify_locations(cafile=candidate)
                break
        else:
            try:
                import certifi  # noqa: PLC0415  # ty: ignore[import-not-found]

                ca_file = certifi.where()
                if ca_file and Path(ca_file).is_file():
                    ctx.load_verify_locations(cafile=ca_file)
            except Exception:  # noqa: BLE001
                LOG.debug("certifi CA bundle unavailable for SSLContext fallback")
    return ctx


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow bounded HTTPS redirects strictly onto allowlisted hosts."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, host_allowed: Callable[[str], bool]) -> None:
        super().__init__()
        self._host_allowed = host_allowed

    def redirect_request(  # noqa: PLR0913, PLR0917
        self,
        req: urllib.request.Request,
        fp: Any,  # noqa: ANN401
        code: int,
        msg: str,
        headers: http_client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            validated = validate_https_url(
                resolved,
                host_allowed=self._host_allowed,
                label="redirect URL",
            )
        except Exception:
            if fp is not None:
                with contextlib.suppress(Exception):
                    fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if new_req is not None:
            orig_host = (urllib.parse.urlsplit(req.full_url).hostname or "").rstrip(".").lower()
            next_host = (urllib.parse.urlsplit(validated).hostname or "").rstrip(".").lower()
            if orig_host != next_host:
                new_req.remove_header("Authorization")
                new_req.remove_header("Cookie")
                new_req.remove_header("X-github-api-version")
                new_req.remove_header("X-GitHub-Api-Version")
        return new_req


def _build_https_opener(host_allowed: Callable[[str], bool]) -> urllib.request.OpenerDirector:
    """Build an OpenerDirector capable of HTTPS only (no HTTP/file/FTP handlers)."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=_create_ssl_context()))
    opener.add_handler(_SafeHttpsRedirectHandler(host_allowed))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.UnknownHandler())
    return opener


def _extract_next_link(headers: object, *, base_url: str | None = None) -> str | None:
    if not headers:
        return None
    get_fn = getattr(headers, "get", None)
    if not callable(get_fn):
        return None
    link_header = get_fn("Link") or get_fn("link")
    if not isinstance(link_header, str) or not link_header:
        return None
    for match in _LINK_ENTRY_RE.finditer(link_header):
        raw_url = match.group(1).strip()
        params = match.group(2)
        rel_match = _LINK_REL_RE.search(params)
        if rel_match is None:
            continue
        rel_value = rel_match.group(1) if rel_match.group(1) is not None else rel_match.group(2)
        rel_tokens = {tok.lower() for tok in (rel_value or "").split() if tok}
        if "next" not in rel_tokens:
            continue
        candidate = (
            urllib.parse.urljoin(base_url, raw_url)
            if base_url is not None and base_url != ""
            else raw_url
        )
        try:
            return validate_https_url(
                candidate,
                host_allowed=is_allowed_api_host,
                label="next releases page URL",
            )
        except UpdateError:
            return None
    return None


def _http_error_detail(exc: urllib.error.HTTPError, repo: str) -> str:
    hdrs: object = getattr(exc, "headers", None)
    if exc.code == 429:
        return "GitHub API rate limit exceeded (HTTP 429)"
    get_header = getattr(hdrs, "get", None)
    if (
        exc.code == 403
        and callable(get_header)
        and (get_header("X-RateLimit-Remaining") == "0" or get_header("Retry-After") is not None)
    ):
        return "GitHub API rate limit exceeded (HTTP 403)"
    if exc.code == 404:
        return f"Release endpoint not found for {repo} (HTTP 404)"
    return f"HTTP {exc.code}"


def _read_download_chunk(response: Any) -> bytes:  # noqa: ANN401
    try:
        raw = response.read(DOWNLOAD_CHUNK_BYTES)
    except TimeoutError as exc:
        raise NetworkUpdateError("Download timed out") from exc
    except ssl.SSLError as exc:
        raise NetworkUpdateError(f"TLS error during download: {exc}") from exc
    except (http.client.HTTPException, OSError) as exc:
        raise NetworkUpdateError(f"Network error during download: {exc}") from exc
    return bytes(raw) if raw else b""


def _write_download_chunk(handle: Any, chunk: bytes) -> None:  # noqa: ANN401
    try:
        handle.write(chunk)
    except OSError as exc:
        raise UpdateError(f"Failed to write update file to disk: {exc}") from exc


def _resolve_content_length(response: object, asset: ReleaseAsset) -> tuple[int, int | None]:
    total_bytes = asset.size
    expected_len: int | None = None
    hdrs = getattr(response, "headers", None)
    header_len = hdrs.get("Content-Length") if hdrs else None
    if isinstance(header_len, str) and header_len.strip().isdigit():
        expected_len = int(header_len.strip())
        total_bytes = expected_len
    if total_bytes > MAX_DOWNLOAD_BYTES:
        raise UpdateError(
            f"Release asset {asset.name!r} exceeds maximum allowed size "
            f"({MAX_DOWNLOAD_BYTES} bytes)"
        )
    return total_bytes, expected_len


def _stream_response_to_handle(
    response: Any,  # noqa: ANN401
    handle: Any,  # noqa: ANN401
    asset: ReleaseAsset,
    *,
    on_progress: Callable[[int, int], None] | None,
    cancel_event: threading.Event | None,
) -> tuple[int, int | None, str]:
    total_bytes, expected_len = _resolve_content_length(response, asset)
    downloaded = 0
    hasher = hashlib.sha256()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("Download cancelled by operator")
        chunk = _read_download_chunk(response)
        if not chunk:
            break
        downloaded += len(chunk)
        if downloaded > MAX_DOWNLOAD_BYTES:
            raise UpdateError(
                f"Downloaded bytes exceeded maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
            )
        _write_download_chunk(handle, chunk)
        hasher.update(chunk)
        if on_progress is not None:
            on_progress(downloaded, total_bytes)
    try:
        handle.flush()
    except OSError as exc:
        raise UpdateError(f"Failed to flush update file to disk: {exc}") from exc
    return downloaded, expected_len, hasher.hexdigest().lower()
