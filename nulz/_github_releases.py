"""Shared toolkit-free GitHub Releases HTTPS transport, ETag/304 cache, and pagination."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import inspect
import json
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import logfile as dashboard_log

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from http.client import HTTPMessage

LOG = dashboard_log.logger()

GITHUB_API_VERSION = "2022-11-28"
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_REDIRECTS = 5

ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_WEB_HOSTS: frozenset[str] = frozenset({"github.com"})
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
CHECKSUM_FILENAMES: frozenset[str] = frozenset({"sha256sums.txt", "sha256sums"})

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LINK_ENTRY_RE = re.compile(r"<([^>]+)>([^,]*)")
_LINK_REL_RE = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]*)"|([^\s;]+))', re.IGNORECASE)
_CACHE_SEG_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ReleaseTransportError(RuntimeError):
    """Base error raised for shared GitHub Release transport and validation failures."""


class ReleaseNetworkError(ReleaseTransportError):
    """Raised when an HTTP/TLS/network request fails."""


class ReleaseChecksumError(ReleaseTransportError):
    """Raised when SHA256SUMS parsing or SHA-256 verification fails."""


class ReleaseCancelledError(ReleaseTransportError):
    """Raised when an operation is cancelled via ``cancel_event``."""


@dataclass(frozen=True)
class TransportErrors:
    """Exception mapping allowing callers to preserve domain-specific error types."""

    base: type[Exception] = ReleaseTransportError
    network: type[Exception] = ReleaseNetworkError
    checksum: type[Exception] = ReleaseChecksumError
    cancelled: type[Exception] = ReleaseCancelledError


DEFAULT_TRANSPORT_ERRORS = TransportErrors()


@dataclass(frozen=True)
class CachedHttpEntry:
    """One cached HTTP response payload paired with its ETag and optional next Link URL."""

    etag: str
    body: bytes
    next_link: str | None = None


class ReleaseETagCache:
    """Thread-safe explicit ETag/If-None-Match cache with page-chain invalidation.

    Owned explicitly by a window or caller (never a module-level global) and
    cleared whenever service overrides change.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, CachedHttpEntry] = {}
        self._page_chains: dict[str, tuple[str, ...]] = {}

    def get(self, url: str) -> CachedHttpEntry | None:
        with self._lock:
            return self._entries.get(url)

    def put(
        self,
        url: str,
        *,
        etag: str,
        body: bytes,
        next_link: str | None = None,
    ) -> None:
        cleaned = etag.strip()
        with self._lock:
            if cleaned:
                self._entries[url] = CachedHttpEntry(
                    etag=cleaned,
                    body=body,
                    next_link=next_link,
                )
            else:
                self._entries.pop(url, None)

    def record_page_chain(self, first_url: str, following_urls: Sequence[str]) -> None:
        chain = tuple(dict.fromkeys(u for u in following_urls if u and u != first_url))
        with self._lock:
            if chain:
                self._page_chains[first_url] = chain
            else:
                self._page_chains.pop(first_url, None)

    def invalidate_following_pages(self, first_url: str) -> None:
        with self._lock:
            prev_chain = self._page_chains.pop(first_url, ())
            for page_url in prev_chain:
                self._entries.pop(page_url, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._page_chains.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def is_allowed_api_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_API_HOSTS


def is_allowed_web_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_WEB_HOSTS


def is_allowed_download_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_DOWNLOAD_HOSTS


def validate_github_repo(repo: str, *, error_cls: type[Exception] = ValueError) -> str:
    """Validate an ``owner/repo`` GitHub repository slug."""
    if not isinstance(repo, str):
        raise error_cls("GitHub repository must be a string")
    cleaned = repo.strip()
    if not _REPO_RE.fullmatch(cleaned):
        raise error_cls(f"invalid GitHub repository slug: {repo!r}")
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise error_cls(f"invalid GitHub repository slug: {repo!r}")
    return cleaned


def validate_https_url(
    url: str,
    *,
    host_allowed: Callable[[str], bool],
    label: str = "URL",
    error_cls: type[Exception] = ReleaseTransportError,
) -> str:
    """Enforce strict HTTPS-only URLs without credentials or control chars on allowlisted hosts."""
    if not isinstance(url, str) or not url.strip():
        raise error_cls(f"missing {label}")
    cleaned = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise error_cls(f"rejected control character in {label}")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise error_cls(f"malformed {label}: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise error_cls(f"rejected non-HTTPS {label}: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise error_cls(f"rejected credentials in {label}")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host or not host_allowed(host):
        raise error_cls(f"rejected untrusted host {host!r} for {label}")
    if port not in (None, 443):
        raise error_cls(f"rejected non-standard HTTPS port {port} for {label}")
    return cleaned


def safe_asset_filename(
    name: str,
    *,
    error_cls: type[Exception] = ReleaseTransportError,
) -> str:
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise error_cls(f"unsafe release asset filename: {name!r}")
    if cleaned in {".", ".."} or Path(cleaned).name != cleaned:
        raise error_cls(f"unsafe release asset filename: {name!r}")
    return cleaned


def safe_cache_segment(raw: str) -> str:
    """Build a collision-free, cross-platform filesystem-safe directory segment for a tag."""
    text = str(raw or "").strip() or "untagged"
    prefix = _CACHE_SEG_BAD_RE.sub("_", text).strip("._")[:48] or "tag"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def parse_api_digest(raw: object) -> str:
    """Parse an optional GitHub Release API ``asset.digest`` (``sha256:<64hex>``)."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.lower().startswith("sha256:"):
        hex_part = cleaned[7:].strip()
        if _SHA256_HEX_RE.fullmatch(hex_part):
            return f"sha256:{hex_part.lower()}"
    return ""


def create_ssl_context() -> ssl.SSLContext:
    """Create a strict TLS >= 1.2 SSLContext, with CA fallback for frozen bundles."""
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


class SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow bounded HTTPS redirects strictly onto allowlisted hosts."""

    max_redirections = MAX_REDIRECTS

    def __init__(
        self,
        host_allowed: Callable[[str], bool],
        *,
        error_cls: type[Exception] = ReleaseTransportError,
    ) -> None:
        super().__init__()
        self._host_allowed = host_allowed
        self._error_cls = error_cls

    def redirect_request(  # noqa: PLR0913, PLR0917
        self,
        req: urllib.request.Request,
        fp: Any,  # noqa: ANN401
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            validated = validate_https_url(
                resolved,
                host_allowed=self._host_allowed,
                label="redirect URL",
                error_cls=self._error_cls,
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
                for hdr in (
                    "Authorization",
                    "Cookie",
                    "X-github-api-version",
                    "X-GitHub-Api-Version",
                    "If-none-match",
                    "If-None-Match",
                ):
                    new_req.remove_header(hdr)
        return new_req


class _ConditionalHTTPErrorProcessor(urllib.request.HTTPErrorProcessor):
    """Return HTTP 304 Not Modified responses directly without converting them to HTTPError."""

    def http_response(
        self,
        request: urllib.request.Request,
        response: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        code = getattr(response, "code", None)
        if code == 304 or (isinstance(code, int) and 200 <= code < 300):
            return response
        return super().http_response(request, response)

    https_response = http_response


def build_https_opener(
    host_allowed: Callable[[str], bool],
    *,
    error_cls: type[Exception] = ReleaseTransportError,
) -> urllib.request.OpenerDirector:
    """Build an OpenerDirector capable of HTTPS only (no HTTP/file/FTP handlers)."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=create_ssl_context()))
    opener.add_handler(SafeHttpsRedirectHandler(host_allowed, error_cls=error_cls))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(_ConditionalHTTPErrorProcessor())
    opener.add_handler(urllib.request.UnknownHandler())
    return opener


def invoke_urlopen(
    urlopen_fn: Callable[..., Any] | None,
    req: urllib.request.Request,
    *,
    timeout: float,
    host_allowed: Callable[[str], bool],
    error_cls: type[Exception] = ReleaseTransportError,
) -> Any:  # noqa: ANN401
    """Invoke either a custom ``urlopen_fn`` DI hook or the default HTTPS-only opener."""
    if urlopen_fn is None:
        return build_https_opener(host_allowed, error_cls=error_cls).open(req, timeout=timeout)
    accepts_timeout = False
    try:
        sig = inspect.signature(urlopen_fn)
        params = sig.parameters
        if "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            accepts_timeout = True
    except (TypeError, ValueError):
        accepts_timeout = True
    if accepts_timeout:
        return urlopen_fn(req, timeout=timeout)
    return urlopen_fn(req)


def _header_get(headers: object, name: str) -> str:
    if headers is None:
        return ""
    get_fn = getattr(headers, "get", None)
    if not callable(get_fn):
        return ""
    raw = get_fn(name)
    if raw is None:
        raw = get_fn(name.lower())
    return str(raw).strip() if isinstance(raw, str) else ""


def _response_status(response: object) -> int | None:
    for attr in ("status", "code"):
        val = getattr(response, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        with contextlib.suppress(Exception):
            val = getcode()
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    return None


def _rate_limit_hint(headers: object) -> str:
    retry_after = _header_get(headers, "Retry-After")
    if retry_after.isdigit():
        return f"; retry after {retry_after}s"
    if retry_after:
        return f"; retry after {retry_after}"
    reset_at = _header_get(headers, "X-RateLimit-Reset")
    if reset_at.isdigit():
        return f"; resets at epoch {reset_at}"
    return ""


def format_http_error(exc: urllib.error.HTTPError, repo: str = "") -> str:
    """Format GitHub HTTP errors with structured HTTP 403/429 rate-limit diagnostics."""
    hdrs: object = getattr(exc, "headers", None)
    if exc.code == 429:
        return f"GitHub API rate limit exceeded (HTTP 429{_rate_limit_hint(hdrs)})"
    if exc.code == 403 and (
        _header_get(hdrs, "X-RateLimit-Remaining") == "0" or bool(_header_get(hdrs, "Retry-After"))
    ):
        return f"GitHub API rate limit exceeded (HTTP 403{_rate_limit_hint(hdrs)})"
    if exc.code == 404:
        if repo:
            return f"Release endpoint not found for {repo} (HTTP 404)"
        return "Release endpoint not found (HTTP 404)"
    return f"HTTP {exc.code}"


def extract_next_link(headers: object, *, base_url: str | None = None) -> str | None:
    """Parse RFC 5988 ``Link: <...>; rel="next"`` header strictly on allowlisted API hosts."""
    link_header = _header_get(headers, "Link")
    if not link_header:
        return None
    for match in _LINK_ENTRY_RE.finditer(link_header):
        raw_url = match.group(1).strip()
        rel_match = _LINK_REL_RE.search(match.group(2))
        if rel_match is None:
            continue
        rel_value = rel_match.group(1) if rel_match.group(1) is not None else rel_match.group(2)
        if "next" not in {tok.lower() for tok in (rel_value or "").split() if tok}:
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
        except ReleaseTransportError:
            return None
    return None


def _close_quietly(obj: object) -> None:
    close_fn = getattr(obj, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            close_fn()


def _dispatch_request(  # noqa: PLR0913
    req: urllib.request.Request,
    *,
    host_allowed: Callable[[str], bool],
    timeout: float,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    urlopen_fn: Callable[..., Any] | None,
    error_cls: type[Exception],
) -> Any:  # noqa: ANN401
    if opener_factory is not None:
        return opener_factory(host_allowed).open(req, timeout=timeout)
    return invoke_urlopen(
        urlopen_fn,
        req,
        timeout=timeout,
        host_allowed=host_allowed,
        error_cls=error_cls,
    )


def open_https_request(  # noqa: PLR0913
    url: str,
    *,
    host_allowed: Callable[[str], bool],
    headers: Mapping[str, str],
    timeout: float,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
    repo: str = "",
    label: str = "request URL",
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
) -> tuple[Any | None, bool, str]:
    """Open an HTTPS GET request supporting ``opener_factory``, ``urlopen_fn``, and HTTP 304.

    Returns ``(response_or_none, is_not_modified, response_etag)``.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise errors.cancelled("Update operation cancelled")
    validated = validate_https_url(
        url,
        host_allowed=host_allowed,
        label=label,
        error_cls=errors.base,
    )
    req_headers = dict(headers)
    host = (urllib.parse.urlsplit(validated).hostname or "").rstrip(".").lower()
    if is_allowed_api_host(host) and "X-GitHub-Api-Version" not in req_headers:
        req_headers["X-GitHub-Api-Version"] = GITHUB_API_VERSION
    req = urllib.request.Request(validated, headers=req_headers, method="GET")  # noqa: S310
    try:
        response = _dispatch_request(
            req,
            host_allowed=host_allowed,
            timeout=timeout,
            opener_factory=opener_factory,
            urlopen_fn=urlopen_fn,
            error_cls=errors.base,
        )
    except urllib.error.HTTPError as exc:
        try:
            if exc.code == 304:
                return None, True, _header_get(getattr(exc, "headers", None), "ETag")
            raise errors.network(format_http_error(exc, repo)) from exc
        finally:
            _close_quietly(exc)
    except urllib.error.URLError as exc:
        raise errors.network(f"Network error: {exc.reason}") from exc
    except TimeoutError as exc:
        raise errors.network("Update request timed out") from exc
    except ssl.SSLError as exc:
        raise errors.network(f"TLS verification failed: {exc}") from exc
    except (http.client.HTTPException, OSError) as exc:
        raise errors.network(f"Connection error: {exc}") from exc

    etag = _header_get(getattr(response, "headers", None), "ETag")
    if _response_status(response) == 304:
        _close_quietly(response)
        return None, True, etag
    return response, False, etag


def read_bounded(
    response: Any,  # noqa: ANN401
    *,
    max_bytes: int,
    cancel_event: threading.Event | None = None,
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
    label: str = "response",
) -> bytes:
    """Read up to ``max_bytes`` from ``response`` while honoring ``cancel_event``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise errors.cancelled("Update check cancelled")
        try:
            chunk = response.read(min(DOWNLOAD_CHUNK_BYTES, max_bytes + 1 - total))
        except TimeoutError as exc:
            raise errors.network("Update request timed out while reading response") from exc
        except ssl.SSLError as exc:
            raise errors.network(f"TLS error while reading response: {exc}") from exc
        except (http.client.HTTPException, OSError) as exc:
            raise errors.network(f"Network error while reading response: {exc}") from exc
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise errors.base(f"{label} exceeded maximum allowed size ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_bytes_conditional(  # noqa: PLR0913
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    host_allowed: Callable[[str], bool],
    headers: Mapping[str, str],
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    repo: str = "",
    label: str = "URL",
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
) -> tuple[bytes, str | None, bool]:
    """Fetch HTTPS bytes with optional ``If-None-Match`` / HTTP ``304`` caching.

    Returns ``(body_bytes, next_link_url, not_modified)``.
    """
    validated = validate_https_url(
        url,
        host_allowed=host_allowed,
        label=label,
        error_cls=errors.base,
    )
    req_headers = dict(headers)
    cached = etag_cache.get(validated) if etag_cache is not None else None
    if cached is not None and cached.etag:
        req_headers["If-None-Match"] = cached.etag

    response, not_modified, resp_etag = open_https_request(
        validated,
        host_allowed=host_allowed,
        headers=req_headers,
        timeout=timeout,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        cancel_event=cancel_event,
        repo=repo,
        label=label,
        errors=errors,
    )
    if not_modified:
        if cached is None:
            raise errors.network(f"Received HTTP 304 Not Modified without cached body for {label}")
        if etag_cache is not None and resp_etag and resp_etag != cached.etag:
            etag_cache.put(
                validated,
                etag=resp_etag,
                body=cached.body,
                next_link=cached.next_link,
            )
        return cached.body, cached.next_link, True

    if response is None:
        raise errors.network(f"Empty response received for {label}")
    try:
        raw_bytes = read_bounded(
            response,
            max_bytes=max_bytes,
            cancel_event=cancel_event,
            errors=errors,
            label=label,
        )
        next_link = extract_next_link(getattr(response, "headers", None), base_url=validated)
    finally:
        _close_quietly(response)

    if etag_cache is not None:
        etag_cache.put(validated, etag=resp_etag, body=raw_bytes, next_link=next_link)
    return raw_bytes, next_link, False


def _decode_releases_page(raw_bytes: bytes, *, error_cls: type[Exception]) -> list[object]:
    try:
        payload: object = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise error_cls("Failed to parse GitHub Releases JSON response") from exc
    if not isinstance(payload, list):
        raise error_cls("GitHub Releases API response must be a JSON array")
    return list(payload)


def fetch_paginated_releases_json(  # noqa: PLR0913
    repo: str,
    *,
    per_page: int,
    max_pages: int,
    user_agent: str,
    timeout: float,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    stop_predicate: Callable[[list[object], str | None], bool] | None = None,
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
) -> tuple[list[object], bool]:
    """Fetch bounded paginated GitHub Releases JSON arrays with ETag/304 page invalidation.

    Returns ``(raw_release_items, all_pages_not_modified)``.
    """
    validated_repo = validate_github_repo(repo, error_cls=errors.base)
    count = max(1, min(100, int(per_page)))
    page_limit = max(1, min(10, int(max_pages)))
    first_url = f"https://api.github.com/repos/{validated_repo}/releases?per_page={count}"
    next_url: str | None = first_url
    raw_items: list[object] = []
    visited_urls: set[str] = set()
    following_urls: list[str] = []
    all_not_modified = True
    first_page_was_200 = False
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }

    for page_idx in range(page_limit):
        if next_url is None or next_url in visited_urls:
            break
        visited_urls.add(next_url)
        raw_bytes, page_next, not_modified = fetch_bytes_conditional(
            next_url,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            host_allowed=is_allowed_api_host,
            headers=headers,
            opener_factory=opener_factory,
            urlopen_fn=urlopen_fn,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            repo=validated_repo,
            label=f"GitHub Releases API ({validated_repo})",
            errors=errors,
        )
        if not not_modified:
            all_not_modified = False
            if page_idx == 0:
                first_page_was_200 = True
                if etag_cache is not None:
                    etag_cache.invalidate_following_pages(first_url)
        if page_idx > 0:
            following_urls.append(next_url)
        payload = _decode_releases_page(raw_bytes, error_cls=errors.base)
        raw_items.extend(payload)
        if not payload or (stop_predicate is not None and stop_predicate(raw_items, page_next)):
            break
        next_url = page_next

    if etag_cache is not None and (first_page_was_200 or following_urls):
        etag_cache.record_page_chain(first_url, following_urls)
    return raw_items, (all_not_modified and bool(visited_urls))


from nulz._github_downloads import (  # noqa: E402
    compute_file_sha256,
    download_verified_file,
    ensure_private_dir,
    parse_sha256sums,
    resolve_expected_sha256,
    stream_response_to_handle,
    verify_file_sha256,
)

__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_DOWNLOAD_HOSTS",
    "ALLOWED_WEB_HOSTS",
    "CHECKSUM_FILENAMES",
    "DEFAULT_TRANSPORT_ERRORS",
    "DOWNLOAD_CHUNK_BYTES",
    "GITHUB_API_VERSION",
    "MAX_API_RESPONSE_BYTES",
    "MAX_MANIFEST_BYTES",
    "MAX_REDIRECTS",
    "CachedHttpEntry",
    "ReleaseCancelledError",
    "ReleaseChecksumError",
    "ReleaseETagCache",
    "ReleaseNetworkError",
    "ReleaseTransportError",
    "SafeHttpsRedirectHandler",
    "TransportErrors",
    "build_https_opener",
    "compute_file_sha256",
    "create_ssl_context",
    "download_verified_file",
    "ensure_private_dir",
    "extract_next_link",
    "fetch_bytes_conditional",
    "fetch_paginated_releases_json",
    "format_http_error",
    "invoke_urlopen",
    "is_allowed_api_host",
    "is_allowed_download_host",
    "is_allowed_web_host",
    "open_https_request",
    "parse_api_digest",
    "parse_sha256sums",
    "read_bounded",
    "resolve_expected_sha256",
    "safe_asset_filename",
    "safe_cache_segment",
    "stream_response_to_handle",
    "validate_github_repo",
    "validate_https_url",
    "verify_file_sha256",
]
