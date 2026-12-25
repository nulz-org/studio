"""Toolkit-free application service abstractions for external I/O boundaries.

Services declared here model thin external boundaries (network catalogs,
software update clients and installers) without depending on any GUI toolkit.
Business logic, controllers, and registries do not belong in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from nulz.brand import GITHUB_REPO, PLUGIN_CATALOG_ASSET_NAME
from nulz.plugins.catalog import (
    load_cached_catalog,
    refresh_catalog_from_github_releases,
    refresh_remote_catalog_cache,
)
from nulz.updater import UpdateClient

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from nulz._github_releases import ReleaseETagCache
    from nulz.plugins.catalog import CatalogEntry

__all__ = [
    "DefaultPluginCatalogService",
    "DefaultUpdateService",
    "PluginCatalogService",
    "UpdateService",
]


@runtime_checkable
class PluginCatalogService(Protocol):
    """Provides plugin catalog entries and the HTTP opener for catalog operations."""

    def load_entries(self) -> Sequence[CatalogEntry]: ...

    @property
    def urlopen_fn(self) -> Callable[..., Any] | None: ...


@dataclass(frozen=True)
class DefaultPluginCatalogService:
    """Default plugin catalog service with local disk cache and non-blocking remote refresh."""

    catalog_entries: Sequence[CatalogEntry] | None = None
    urlopen_fn: Callable[..., Any] | None = None
    github_repo: str = GITHUB_REPO
    asset_name: str = PLUGIN_CATALOG_ASSET_NAME
    remote_catalog_url: str = ""
    cache_path: Path | None = None

    def load_entries(self, *, include_prereleases: bool = False) -> Sequence[CatalogEntry]:
        """Return local catalog entries immediately without network I/O."""
        if self.catalog_entries is not None:
            return self.catalog_entries
        return load_cached_catalog(self.cache_path, include_prereleases=include_prereleases)

    def refresh_remote_entries(
        self,
        *,
        include_prereleases: bool = False,
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> Sequence[CatalogEntry]:
        """Fetch remote catalog over HTTPS, update local disk cache, or fall back cleanly."""
        if self.catalog_entries is not None:
            return self.catalog_entries
        if self.remote_catalog_url:
            return refresh_remote_catalog_cache(
                self.remote_catalog_url,
                cache_path=self.cache_path,
                urlopen_fn=self.urlopen_fn,
                cancel_event=cancel_event,
                etag_cache=etag_cache,
            )
        if not self.github_repo:
            return load_cached_catalog(self.cache_path, include_prereleases=include_prereleases)
        return refresh_catalog_from_github_releases(
            self.github_repo,
            asset_name=self.asset_name,
            include_prereleases=include_prereleases,
            cache_path=self.cache_path,
            urlopen_fn=self.urlopen_fn,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
        )


@runtime_checkable
class UpdateService(Protocol):
    """Creates UpdateClient instances and optionally supplies the updater process spawner."""

    def create_client(self) -> UpdateClient: ...

    @property
    def popen_fn(self) -> Callable[..., Any] | None: ...


@dataclass(frozen=True)
class DefaultUpdateService:
    """Default software-update service backed by GitHub Releases UpdateClient.

    ``popen_fn`` is a narrow process-spawn boundary passed to
    ``execute_prepared_update`` only after mandatory ``prepare_verified_update``,
    SHA-256 re-verification, and ``check_install_safety`` checks pass.
    """

    client_factory: Callable[[], UpdateClient] = UpdateClient
    popen_fn: Callable[..., Any] | None = None

    def create_client(self) -> UpdateClient:
        return self.client_factory()
