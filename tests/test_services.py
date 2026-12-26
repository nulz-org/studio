"""Toolkit-free unit tests for nulz.services abstractions and default implementations."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from nulz.plugins.catalog import CatalogEntry, load_bundled_catalog
from nulz.services import (
    DefaultPluginCatalogService,
    DefaultUpdateService,
    PluginCatalogService,
    UpdateService,
)
from nulz.updater import UpdateClient


def test_services_module_is_toolkit_free() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import nulz.services; "
                "assert not any(k == 'PySide6' or k.startswith('PySide6.') for k in sys.modules)"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_default_plugin_catalog_service_defaults_and_overrides(tmp_path: Path) -> None:
    default_svc = DefaultPluginCatalogService()
    assert isinstance(default_svc, PluginCatalogService)
    assert default_svc.cache_path is None
    assert default_svc.urlopen_fn is None

    isolated_svc = DefaultPluginCatalogService(cache_path=tmp_path / "missing-catalog-cache.json")
    entries = isolated_svc.load_entries()
    bundled = load_bundled_catalog()
    assert entries == bundled
    assert all(isinstance(entry, CatalogEntry) for entry in entries)

    sentinel_entries = cast("Any", (object(),))

    def _fake_urlopen(url: str) -> str:
        return url

    custom_svc = DefaultPluginCatalogService(
        catalog_entries=sentinel_entries,
        urlopen_fn=_fake_urlopen,
    )
    assert isinstance(custom_svc, PluginCatalogService)
    assert custom_svc.load_entries() is sentinel_entries
    assert custom_svc.urlopen_fn is _fake_urlopen

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", custom_svc).urlopen_fn = None


def test_default_update_service_defaults_and_overrides() -> None:
    default_svc = DefaultUpdateService()
    assert isinstance(default_svc, UpdateService)
    assert default_svc.popen_fn is None
    client = default_svc.create_client()
    assert isinstance(client, UpdateClient)

    fake_client = object()

    def _fake_popen(*_args: object, **_kwargs: object) -> object:
        return object()

    custom_svc = DefaultUpdateService(
        client_factory=lambda: cast("Any", fake_client),
        popen_fn=_fake_popen,
    )
    assert isinstance(custom_svc, UpdateService)
    assert custom_svc.create_client() is fake_client
    assert custom_svc.popen_fn is _fake_popen

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", custom_svc).popen_fn = None
