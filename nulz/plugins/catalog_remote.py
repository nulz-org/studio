"""Remote plugin catalog fetch, local disk cache, and bundled catalog merging."""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._github_downloads import ensure_private_dir
from nulz._updater_checksums import default_staging_root
from nulz.plugins.catalog_models import (
    CatalogEntry,
    _parse_catalog_payload,
    load_bundled_catalog,
)
from nulz.plugins.catalog_net import (
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_SCHEMA_VERSION,
    DEFAULT_CATALOG_TIMEOUT,
    MAX_API_RESPONSE_BYTES,
    PluginCatalogCancelledError,
    PluginCatalogError,
    ReleaseETagCache,
    _fetch_bytes,
    _validate_https_url,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Sequence

_CATALOG_CACHE_FILENAME = "plugin-catalog-cache.json"


def _merge_catalog_entries(
    bundled: Sequence[CatalogEntry],
    remote: Sequence[CatalogEntry],
) -> tuple[CatalogEntry, ...]:
    merged: dict[str, CatalogEntry] = {entry.plugin_id: entry for entry in bundled}
    order = [entry.plugin_id for entry in bundled]
    for entry in remote:
        if entry.plugin_id not in merged:
            order.append(entry.plugin_id)
        merged[entry.plugin_id] = entry
    return tuple(merged[pid] for pid in order)


def default_catalog_cache_path() -> Path:
    """Return the per-user local disk cache path for the remote plugin catalog."""
    return default_staging_root() / _CATALOG_CACHE_FILENAME


def load_cached_catalog(cache_path: Path | None = None) -> tuple[CatalogEntry, ...]:
    """Load bundled catalog merged with any valid local disk cache (strictly local, non-blocking).

    Falls back fail-closed to the bundled catalog if the cache is absent, symlinked, or corrupt.
    """
    bundled = load_bundled_catalog()
    target = default_catalog_cache_path() if cache_path is None else Path(cache_path)
    if target.is_symlink() or not target.is_file():
        return bundled
    try:
        if target.stat().st_size > MAX_API_RESPONSE_BYTES:
            return bundled
        raw = json.loads(target.read_text(encoding="utf-8"))
        cached_entries = _parse_catalog_payload(raw)
    except (OSError, UnicodeDecodeError, ValueError, PluginCatalogError):
        return bundled
    return _merge_catalog_entries(bundled, cached_entries)


def save_catalog_cache(
    entries: Sequence[CatalogEntry],
    cache_path: Path | None = None,
) -> Path:
    """Atomically persist validated catalog entries to the local disk cache."""
    target = default_catalog_cache_path() if cache_path is None else Path(cache_path)
    ensure_private_dir(target.parent, error_cls=PluginCatalogError)
    if target.is_symlink():
        target.unlink(missing_ok=True)
    document = {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "plugins": [entry.to_dict() for entry in entries],
    }
    payload = json.dumps(document, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".catalog_cache_", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def fetch_remote_catalog(  # noqa: PLR0913
    url: str,
    *,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
) -> tuple[CatalogEntry, ...]:
    """Fetch a remote catalog JSON over HTTPS and merge cleanly with the bundled catalog.

    Rejects non-HTTPS or untrusted host URLs with ``PluginCatalogError`` (fail-closed).
    Falls back cleanly to the bundled catalog when offline or when remote parsing fails.
    """
    bundled = load_bundled_catalog()
    validated = _validate_https_url(
        url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, label="remote catalog URL"
    )
    try:
        payload = _fetch_bytes(
            validated,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            label="remote catalog",
        )
        remote_entries = _parse_catalog_payload(json.loads(payload.decode("utf-8")))
    except PluginCatalogCancelledError:
        raise
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return bundled

    return _merge_catalog_entries(bundled, remote_entries)


def refresh_remote_catalog_cache(  # noqa: PLR0913
    url: str,
    *,
    cache_path: Path | None = None,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
) -> tuple[CatalogEntry, ...]:
    """Refresh remote catalog over HTTPS, persist to local disk cache, or fall back locally."""
    bundled = load_bundled_catalog()
    validated = _validate_https_url(
        url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, label="remote catalog URL"
    )
    try:
        payload = _fetch_bytes(
            validated,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            label="remote catalog",
        )
        remote_entries = _parse_catalog_payload(json.loads(payload.decode("utf-8")))
    except PluginCatalogCancelledError:
        raise
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return load_cached_catalog(cache_path)

    merged = _merge_catalog_entries(bundled, remote_entries)
    with suppress(OSError, PluginCatalogError):
        save_catalog_cache(remote_entries, cache_path=cache_path)
    return merged


__all__ = [
    "default_catalog_cache_path",
    "fetch_remote_catalog",
    "load_cached_catalog",
    "refresh_remote_catalog_cache",
    "save_catalog_cache",
]
