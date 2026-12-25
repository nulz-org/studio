"""HTTPS-only transport adapters for ``nulz.updater`` backed by ``nulz._github_releases``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nulz._github_releases import (
    SafeHttpsRedirectHandler,
    TransportErrors,
    build_https_opener,
    create_ssl_context,
    extract_next_link,
    format_http_error,
    stream_response_to_handle,
)
from nulz._updater_types import (
    MAX_DOWNLOAD_BYTES,
    ChecksumError,
    NetworkUpdateError,
    ReleaseAsset,
    UpdateCancelledError,
    UpdateError,
)

if TYPE_CHECKING:
    import ssl
    import threading
    import urllib.error
    import urllib.request
    from collections.abc import Callable

UPDATER_TRANSPORT_ERRORS = TransportErrors(
    base=UpdateError,
    network=NetworkUpdateError,
    checksum=ChecksumError,
    cancelled=UpdateCancelledError,
)


def _create_ssl_context() -> ssl.SSLContext:
    return create_ssl_context()


class _SafeHttpsRedirectHandler(SafeHttpsRedirectHandler):
    """Redirect handler preserving ``UpdateError`` for updater callers and tests."""

    def __init__(self, host_allowed: Callable[[str], bool]) -> None:
        super().__init__(host_allowed, error_cls=UpdateError)


def _build_https_opener(host_allowed: Callable[[str], bool]) -> urllib.request.OpenerDirector:
    return build_https_opener(host_allowed, error_cls=UpdateError)


def _extract_next_link(headers: object, *, base_url: str | None = None) -> str | None:
    return extract_next_link(headers, base_url=base_url)


def _http_error_detail(exc: urllib.error.HTTPError, repo: str) -> str:
    return format_http_error(exc, repo)


def _stream_response_to_handle(
    response: Any,  # noqa: ANN401
    handle: Any,  # noqa: ANN401
    asset: ReleaseAsset,
    *,
    on_progress: Callable[[int, int], None] | None,
    cancel_event: threading.Event | None,
) -> tuple[int, int | None, str]:
    return stream_response_to_handle(
        response,
        handle,
        asset_name=asset.name,
        asset_size=asset.size,
        max_bytes=MAX_DOWNLOAD_BYTES,
        on_progress=on_progress,
        cancel_event=cancel_event,
        errors=UPDATER_TRANSPORT_ERRORS,
    )


__all__ = [
    "UPDATER_TRANSPORT_ERRORS",
    "_SafeHttpsRedirectHandler",
    "_build_https_opener",
    "_create_ssl_context",
    "_extract_next_link",
    "_http_error_detail",
    "_stream_response_to_handle",
]
