"""Thin re-export shim and catalog transport wrappers backed by ``nulz._github_releases``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nulz._github_releases import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
    ALLOWED_WEB_HOSTS,
    CHECKSUM_FILENAMES,
    DOWNLOAD_CHUNK_BYTES,
    MAX_API_RESPONSE_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_REDIRECTS,
    ReleaseETagCache,
    SafeHttpsRedirectHandler,
    TransportErrors,
    build_https_opener,
    compute_file_sha256,
    create_ssl_context,
    download_verified_file,
    fetch_bytes_conditional,
    fetch_paginated_releases_json,
    invoke_urlopen,
    open_https_request,
    parse_api_digest,
    safe_cache_segment,
    stream_response_to_handle,
)
from nulz._github_releases import (
    parse_sha256sums as _shared_parse_sha256sums,
)
from nulz._github_releases import (
    resolve_expected_sha256 as _shared_resolve_expected_sha256,
)
from nulz._github_releases import (
    validate_github_repo as _shared_validate_github_repo,
)
from nulz._github_releases import (
    validate_https_url as _shared_validate_https_url,
)
from nulz._github_releases import (
    verify_file_sha256 as _shared_verify_file_sha256,
)
from nulz.version import SemVer, parse_semver

if TYPE_CHECKING:
    import ssl
    import threading
    import urllib.request
    from collections.abc import Callable, Mapping

CATALOG_SCHEMA_VERSION = "1.0"
INSTALL_META_FILENAME = ".install-meta.json"

DEFAULT_CATALOG_TIMEOUT = 10.0
DEFAULT_RELEASE_TIMEOUT = 15.0
DEFAULT_DOWNLOAD_TIMEOUT = 30.0
MAX_CHECKSUM_BYTES = MAX_MANIFEST_BYTES
MAX_PLUGIN_ARCHIVE_BYTES = 32 * 1024 * 1024
DEFAULT_PLUGIN_RELEASES_PER_PAGE = 30
MAX_PLUGIN_RELEASE_PAGES = 4
CATALOG_USER_AGENT = "nulz-plugin-catalog/1.0"

UpdateStatus = Literal["up_to_date", "update_available", "incompatible", "error"]


class PluginCatalogError(RuntimeError):
    """Raised on plugin catalog validation, download, checksum, or install failure."""


class PluginCatalogCancelledError(PluginCatalogError):
    """Raised when a plugin catalog check or download is cancelled by the operator."""


CATALOG_TRANSPORT_ERRORS = TransportErrors(
    base=PluginCatalogError,
    network=PluginCatalogError,
    checksum=PluginCatalogError,
    cancelled=PluginCatalogCancelledError,
)


def _host_predicate(allowed_hosts: frozenset[str]) -> Callable[[str], bool]:
    def _check(host: str) -> bool:
        return host.rstrip(".").lower() in allowed_hosts

    return _check


def _validate_github_repo(repo: str) -> str:
    return _shared_validate_github_repo(repo, error_cls=PluginCatalogError)


def _validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
    label: str = "URL",
) -> str:
    return _shared_validate_https_url(
        url,
        host_allowed=_host_predicate(allowed_hosts),
        label=label,
        error_cls=PluginCatalogError,
    )


def _create_ssl_context() -> ssl.SSLContext:
    return create_ssl_context()


class _SafeHttpsRedirectHandler(SafeHttpsRedirectHandler):
    """Redirect handler shim preserving ``PluginCatalogError`` and set-based host allowlist."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__(_host_predicate(allowed_hosts), error_cls=PluginCatalogError)


def _build_https_opener(
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
) -> urllib.request.OpenerDirector:
    return build_https_opener(_host_predicate(allowed_hosts), error_cls=PluginCatalogError)


def _invoke_urlopen(
    urlopen_fn: Callable[..., Any] | None,
    req: urllib.request.Request,
    *,
    timeout: float,
    allowed_hosts: frozenset[str],
) -> Any:  # noqa: ANN401
    return invoke_urlopen(
        urlopen_fn,
        req,
        timeout=timeout,
        host_allowed=_host_predicate(allowed_hosts),
        error_cls=PluginCatalogError,
    )


def _fetch_bytes(  # noqa: PLR0913
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    allowed_hosts: frozenset[str],
    headers: Mapping[str, str] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    validate_fn: Callable[[bytes], object] | None = None,
    repo: str = "",
    label: str = "URL",
) -> bytes:
    req_headers = {"User-Agent": CATALOG_USER_AGENT}
    if headers is not None:
        req_headers.update(headers)
    raw_bytes, _next_link, _not_modified = fetch_bytes_conditional(
        url,
        max_bytes=max_bytes,
        timeout=timeout,
        host_allowed=_host_predicate(allowed_hosts),
        headers=req_headers,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
        validate_fn=validate_fn,
        repo=repo,
        label=label,
        errors=CATALOG_TRANSPORT_ERRORS,
    )
    return raw_bytes


def _download_to_file(  # noqa: PLR0913
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
    allowed_hosts: frozenset[str],
    expected_size: int = 0,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    stage: str = "download",
    label: str = "plugin asset",
) -> int:
    response, not_modified, _etag = open_https_request(
        url,
        host_allowed=_host_predicate(allowed_hosts),
        headers={
            "User-Agent": CATALOG_USER_AGENT,
            "Accept": "application/octet-stream",
        },
        timeout=timeout,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        cancel_event=cancel_event,
        label=label,
        errors=CATALOG_TRANSPORT_ERRORS,
    )
    if not_modified or response is None:
        raise PluginCatalogError(f"Unexpected empty HTTP 304 response downloading {label}")
    try:
        with Path(dest).open("wb") as out_fh:
            downloaded, expected_len, _sha = stream_response_to_handle(
                response,
                out_fh,
                asset_name=label,
                asset_size=expected_size,
                max_bytes=max_bytes,
                on_progress=(
                    (lambda done, total: progress_cb(stage, done, total))
                    if progress_cb is not None
                    else None
                ),
                cancel_event=cancel_event,
                errors=CATALOG_TRANSPORT_ERRORS,
            )
    finally:
        close_fn = getattr(response, "close", None)
        if callable(close_fn):
            close_fn()
    if downloaded == 0:
        raise PluginCatalogError(f"Downloaded 0 bytes for {label}")
    if expected_len is not None and downloaded != expected_len:
        raise PluginCatalogError(
            f"Incomplete download for {label}: received {downloaded} of {expected_len} bytes"
        )
    return downloaded


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` content into ``{filename: lowercase_64hex}``."""
    return _shared_parse_sha256sums(text, error_cls=PluginCatalogError)


def resolve_expected_sha256(
    manifest_text: str,
    asset_name: str,
    *,
    api_digest: str = "",
) -> str:
    """Resolve and cross-check the expected SHA-256 hex digest for ``asset_name``."""
    return _shared_resolve_expected_sha256(
        manifest_text,
        asset_name,
        api_digest=api_digest,
        error_cls=PluginCatalogError,
    )


def verify_file_sha256(path: Path | str, expected_sha256: str) -> str:
    """Verify ``path`` against ``expected_sha256`` (fail-closed) and return actual hex digest."""
    return _shared_verify_file_sha256(path, expected_sha256, error_cls=PluginCatalogError)


__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_DOWNLOAD_HOSTS",
    "ALLOWED_WEB_HOSTS",
    "CATALOG_SCHEMA_VERSION",
    "CATALOG_TRANSPORT_ERRORS",
    "CATALOG_USER_AGENT",
    "CHECKSUM_FILENAMES",
    "DEFAULT_CATALOG_TIMEOUT",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_PLUGIN_RELEASES_PER_PAGE",
    "DEFAULT_RELEASE_TIMEOUT",
    "DOWNLOAD_CHUNK_BYTES",
    "INSTALL_META_FILENAME",
    "MAX_API_RESPONSE_BYTES",
    "MAX_CHECKSUM_BYTES",
    "MAX_PLUGIN_ARCHIVE_BYTES",
    "MAX_PLUGIN_RELEASE_PAGES",
    "MAX_REDIRECTS",
    "PluginCatalogCancelledError",
    "PluginCatalogError",
    "ReleaseETagCache",
    "SemVer",
    "UpdateStatus",
    "_SafeHttpsRedirectHandler",
    "_build_https_opener",
    "_create_ssl_context",
    "_download_to_file",
    "_fetch_bytes",
    "_invoke_urlopen",
    "_validate_github_repo",
    "_validate_https_url",
    "compute_file_sha256",
    "download_verified_file",
    "fetch_paginated_releases_json",
    "parse_api_digest",
    "parse_semver",
    "parse_sha256sums",
    "resolve_expected_sha256",
    "safe_cache_segment",
    "verify_file_sha256",
]
