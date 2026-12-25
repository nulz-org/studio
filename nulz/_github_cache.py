"""Thread-safe ETag/If-None-Match and checksum manifest cache for GitHub Releases."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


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
        self._checksum_manifests: dict[str, dict[str, str]] = {}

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

    def invalidate(self, url: str) -> None:
        with self._lock:
            self._entries.pop(url, None)
            prev_chain = self._page_chains.pop(url, ())
            for page_url in prev_chain:
                self._entries.pop(page_url, None)

    def get_checksum_manifest(self, url: str) -> dict[str, str] | None:
        with self._lock:
            cached = self._checksum_manifests.get(url)
            return dict(cached) if cached is not None else None

    def put_checksum_manifest(self, url: str, mapping: Mapping[str, str]) -> None:
        cleaned = {str(k): str(v) for k, v in mapping.items()}
        with self._lock:
            self._checksum_manifests[url] = cleaned

    def invalidate_checksum_manifest(self, url: str) -> None:
        with self._lock:
            self._checksum_manifests.pop(url, None)

    def record_page_chain(
        self,
        first_url: str,
        following_urls: Sequence[str],
        *,
        replace: bool = True,
    ) -> None:
        new_urls = tuple(dict.fromkeys(u for u in following_urls if u and u != first_url))
        with self._lock:
            if replace:
                chain = new_urls
            else:
                existing = self._page_chains.get(first_url, ())
                chain = tuple(dict.fromkeys((*existing, *new_urls)))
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
            self._checksum_manifests.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


__all__ = [
    "CachedHttpEntry",
    "ReleaseETagCache",
]
