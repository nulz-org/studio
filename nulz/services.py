"""Toolkit-free application service abstractions for external I/O boundaries.

Services declared here model thin external boundaries (network catalogs,
software update clients and installers) without depending on any GUI toolkit.
Business logic, controllers, and registries do not belong in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from nulz.plugins.catalog import load_bundled_catalog
from nulz.updater import UpdateClient

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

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
    """Default plugin catalog service using the bundled catalog and standard HTTPS opener."""

    catalog_entries: Sequence[CatalogEntry] | None = None
    urlopen_fn: Callable[..., Any] | None = None

    def load_entries(self) -> Sequence[CatalogEntry]:
        if self.catalog_entries is not None:
            return self.catalog_entries
        return load_bundled_catalog()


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
